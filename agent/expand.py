"""The expansion machine: repeatable units, placed by rule as ore, ground and research allow.

  bin/expand targets [--by iron|science]   1x / 10x / 100x table from the game's recipes
  bin/expand unit KIND --at X Y [--dry] [options]   one unit -> plans/x-KIND-NN.json
        mine    drills on both sides of belts across one strip of the ore patch nearest X Y,
                collector belt to a pickup tile at the patch edge   [--exit north|south]
        smelt   furnace column, top-left tile X Y   [--n N] [--rows 1|2] [--tier stone-furnace|
                steel-furnace|electric-furnace] [--entry west|east]
        trunk   belt + small poles along a polyline   --at X Y --to X Y [--via X Y ...]
        array   smelt array: N lanes of furnaces on both sides of an ore belt and a coal belt,
                feeder chests for settlers, depot chests, plates on east   --lanes N
                [--belt fast|yellow] [--furnace steel|stone] [--item iron-plate] [--search]
        supply  depot chests filled by fast inserters along a belt that starts at X Y
                [--dir west|east|north|south] [--chests K] [--item iron-plate]
        cell    what `next` places: mine strip + furnace column beside the patch + fuel chest +
                local depot + own solar field and radar, one plan (x-iron-NN, x-copper-NN)
                [--tier T] [--power auto|solar|grid]
        radar   a radar with its own solar panels (at X Y, or without --at the best edge site)
        solar   a solar field at X Y   [--panels N] [--radar]
        chain   mine + long ore trunk + column at a hub of config/expand.json (coal from a belt)
  bin/expand upgrade PLAN TIER [--dry]     furnaces of a smelt/chain plan replaced in place
  bin/expand status                        constraints in rank order, supply/demand, distance to 10x/100x
  bin/expand next [--n K] [--save]         the K next units by the bottleneck rule, plan-graph lines
  bin/expand check PLAN...                 agent.oil.check of x- plans
  bin/expand east [--save]                 the east iron plant (x-east-plant) and its trunk (x-east-trunk)
  bin/expand fuel UNIT... --from PLAN [--taker X,Y,DROP] [--save]   coal by belt from PLAN's coal tail to each unit
  bin/expand share PLAN [--dry]            a unit's depot row behind a splitter: builders get a share, the rest goes on
  bin/expand splice PLAN X Y DIR [left|right] [--dry]   a splitter (top-left X Y) into a belt of a saved plan
  bin/expand patch ID|X,Y [--save]         a plant on one patch (atlas id, or the patch nearest X,Y)
  bin/expand all-iron|all-copper [--save]  plants on every charted patch, safe and nearest first

Everything is read from runtime/world.db, runtime/ratio-cache.json, plans/ and config/: no RCON.
Docs: docs/expand.md.
"""
import json
import math
from collections import Counter
import sqlite3
import sys
import time

from . import layout
from .layout import STEP, Plan, heading
from .paths import ROOT, write_atomic

CONFIG = ROOT / "config" / "expand.json"
RUNTIME = ROOT / "runtime"
DB = RUNTIME / "world.db"
ORES = ("iron-ore", "copper-ore", "coal", "stone")
PLATE = {"iron-ore": "iron-plate", "copper-ore": "copper-plate", "stone": "stone-brick"}
TIERS = ["stone-furnace", "steel-furnace", "electric-furnace"]
TIER_TECH = {"stone-furnace": None, "steel-furnace": "advanced-material-processing",
             "electric-furnace": "advanced-material-processing-2"}


def config():
    """config/expand.json with every distance, count and budget that should grow with the
    factory derived from it (agent/extent.py): a key NAME_frac (a share of the factory's span)
    or NAME_share (minutes of the factory's income of an item) wins over the fixed NAME.
    Without either, the defaults in SCALED stand in (the fixed values of 2026-12-19 divided by
    that day's span, 1,836 tiles, and income). Game physics (reach, wire, rates) stay fixed."""
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    return scaled(cfg)


# where: key path -> ("frac", share of the span) | ("plans", share of the plan files) |
#        ("income", item, minutes of income). The comment is the fixed number it replaces.
SCALED = {
    ("grid_reach",): ("frac", 0.044),             # 80 tiles: a standing pole this near powers a unit
    ("site_search",): ("frac", 0.14),             # 260 tiles: free ground searched around a site
    ("array", "grid_reach"): ("frac", 0.16),      # 300
    ("patch", "grid_reach"): ("frac", 0.16),      # 300
    ("patch", "belt_haul_max"): ("frac", 0.22),   # 400: beyond this plates go by train
    ("plant", "grid_reach"): ("frac", 0.16),      # 300
    ("link", "grid_reach"): ("frac", 0.022),      # 40
    ("keep",): ("plans", 0.03),                   # 3 unfinished x- plans kept queued
    ("guard_iron",): ("income", "iron-plate", 1.3),   # 1,500 iron charged for a guard
}


def scaled(cfg, ext=None):
    from . import extent as ex
    try:
        e = ext or ex.extent()
        span = e["span"]
        plans = e.get("plans") or 0
        plans = plans if isinstance(plans, int) else len(plans)
        inc = ex.income() if ext is None else (ext.get("income") or {})
    except (OSError, ValueError, KeyError, TypeError):   # no census or plans yet: the config's own numbers stand
        return cfg
    for path, rule in SCALED.items():
        node = cfg
        for k in path[:-1]:
            node = node.setdefault(k, {}) if isinstance(node, dict) else {}
        key = path[-1]
        if f"{key}_frac" in node:
            node[key] = round(node[f"{key}_frac"] * span)
        elif f"{key}_share" in node and rule[0] == "income":
            node[key] = round(node[f"{key}_share"] * (inc.get(rule[1]) or 0))
        elif rule[0] == "frac":
            node[key] = round(rule[1] * span)
        elif rule[0] == "plans" and plans:
            node[key] = max(1, round(rule[1] * plans))
        elif rule[0] == "income" and inc.get(rule[1]):
            node[key] = round(rule[2] * inc[rule[1]])
    cfg["_span"] = span
    cfg["_centre"] = list(e.get("centre") or (0, 0))
    return cfg


# ---------------------------------------------------------------- the game's numbers

class Game:
    """Rates and costs from the recipe table and the prototype cache (nothing typed in)."""

    def __init__(self):
        from . import scale
        self.scale = scale
        self.d = scale.Data()
        cache = json.loads(scale.CACHE.read_text(encoding="utf-8"))["data"]
        self.cache = cache
        self.machines, self.recipes = self.d.machines, self.d.recipes
        self.mining_bonus = cache.get("force", {}).get("mining_productivity", 0)
        # the cache is refreshed rarely: every researched mining-productivity level is +10%
        levels = sum(1 for n in range(1, 4) if self.researched(f"mining-productivity-{n}"))
        self.mining_bonus = max(self.mining_bonus, 0.1 * levels)

    def belt(self, item="transport-belt"):
        """Items a minute, both lanes."""
        return self.cache["belts"][item] * 480 * 60

    def drill(self, ore="iron-ore", bonus=None):
        """Ore a minute of one electric drill."""
        bonus = self.mining_bonus if bonus is None else bonus
        return self.machines["electric-mining-drill"]["speed"] / self.cache["mining"].get(ore, 1) * 60 * (1 + bonus)

    def furnace(self, tier, product="iron-plate"):
        """Products a minute of one furnace."""
        r = self.recipes[product]
        return self.machines[tier]["speed"] * 60 / r["seconds"] * r["out"][product]

    def ore_per(self, product="iron-plate"):
        r = self.recipes[product]
        return sum(r["in"].values()) / r["out"][product]

    def coal(self, tier):
        """Coal a minute a working furnace burns (0 for electric)."""
        m = self.machines[tier]
        return m["watts"] / self.d.coal_joules * 60 if m.get("burner") else 0.0

    def watts(self, item):
        m = self.machines.get(item)
        if m and not m.get("burner"):
            return m["watts"] + m.get("drain", 0)
        return self.scale.INSERTER_WATTS.get(item, 0)

    def inserter(self, item):
        """Swings a minute (one item each without stack bonus)."""
        return self.cache["inserters"][item]["rotation"] * 3600

    def raw(self, bill):
        """{item: n} -> raw materials {ore or unmade item: amount} through the recipes."""
        out = {}

        def walk(item, n, depth=0):
            r = self.recipes.get(item)
            if not r or item not in r["out"] or depth > 12 or item in ORES:
                out[item] = out.get(item, 0) + n
                return
            for i, a in r["in"].items():
                walk(i, a * n / r["out"][item], depth + 1)

        for item, n in bill.items():
            walk(item, n)
        return out

    def researched(self, tech):
        t = self.d.tech.get(tech)
        return bool(t and t["researched"])

    def best_tier(self):
        return [t for t in TIERS if not TIER_TECH[t] or self.researched(TIER_TECH[t])][-1]


def cost(g, plan_or_entities):
    """Iron and copper ore (= plates) in everything the plan places."""
    ents = plan_or_entities.entities if hasattr(plan_or_entities, "entities") else plan_or_entities
    bill = {}
    for e in ents:
        bill[e["item"]] = bill.get(e["item"], 0) + 1
    raw = g.raw(bill)
    return {"entities": len(ents), "iron": round(raw.get("iron-ore", 0)), "copper": round(raw.get("copper-ore", 0)),
            "kw": round(sum(g.watts(e["item"]) for e in ents) / 1000)}


# ---------------------------------------------------------------- the map

def patches(db=None):
    """Ore patches of the atlas (table patch in world.db)."""
    db = db or sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    cols = ("id name amount x1 y1 x2 y2 cx cy dist nest_dist nest_x nest_y nest_spawners partial drills per_min").split()
    try:
        rows = db.execute(f"select {', '.join(cols)} from patch where kind = 'ore'").fetchall()
    except sqlite3.OperationalError:
        return []
    return [dict(zip(cols, r)) for r in rows]


def strips(patch, width):
    """Collector columns of the mine units that fit across the patch, west to east."""
    w = patch["x2"] - patch["x1"] + 1
    n = max(1, w // width)
    off = patch["x1"] + (w - n * width) // 2 + width // 2
    return [off + width * i for i in range(n)]


def claimed(p, patch, cx, width):
    """Drills other plans have (or the world has) inside the strip around column cx."""
    half = width // 2
    tiles = {t for t in list(p.reserved) + list(p.world.solid)
             if cx - half <= t[0] <= cx + half and patch["y1"] - 1 <= t[1] <= patch["y2"] + 1}
    return sum(1 for t in tiles if p.reserved.get(t, ("", ""))[1] == "electric-mining-drill"
               or p.world.solid.get(t) == "electric-mining-drill") // 9


def solar_ok(dist, load_w):
    """The user's rule (agent/power2.py wanted_ties): solar panels only for a remote and small
    load: farther from the grid than REMOTE_SHARE of the factory's span AND drawing at most
    SMALL_SHARE of the grid's capacity. Everything else gets a pole line to the grid."""
    try:
        from . import power2
        from .extent import frac
        return dist > frac(power2.REMOTE_SHARE) and load_w <= power2.SMALL_SHARE * power2.grid_capacity_w()
    except Exception:
        return False


def nearest_pole(p, x, y, reach=None):
    """The closest small pole that stands or that another plan lays (within `reach`; by
    default a fifth of the factory's span, was 400 tiles)."""
    if reach is None:
        reach = config().get("_span", 1836) * 0.22
    best, at = reach * reach, None
    for src in (p.world.solid, {t: v[1] for t, v in p.reserved.items()}):
        for t, name in src.items():
            if name == "small-electric-pole":
                d = (t[0] - x) ** 2 + (t[1] - y) ** 2
                if d < best:
                    best, at = d, t
    return at


_CHARTED = {}


def known(x, y):
    """The tile is on charted ground (world.db knows its water and trees). True when the
    charted table is missing (tests)."""
    if "set" not in _CHARTED:
        try:
            db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
            _CHARTED["set"] = {(cx, cy) for cx, cy in db.execute("select cx, cy from charted")}
        except sqlite3.Error:
            _CHARTED["set"] = set()
    return not _CHARTED["set"] or (x // 32, y // 32) in _CHARTED["set"]


def find_site(p, w, h, near, radius, step=4, wild=0.01):
    """Top-left tile of the free w x h box closest to `near` (no ore, water, building, plan);
    boxes with more than the share `wild` of trees and rocks only when no other is found."""
    ok = lambda x, y: p._can(x, y) and (x, y) not in p.world.ore and known(x, y)
    cands = sorted(((dx * dx + dy * dy, dx, dy) for dx in range(-radius, radius + 1, step)
                    for dy in range(-radius, radius + 1, step)))
    wooded = None
    for _, dx, dy in cands:
        x0, y0 = int(near[0]) + dx - w // 2, int(near[1]) + dy - h // 2
        # corners and a sparse grid first: most boxes fail fast
        if not all(ok(x0 + i, y0 + j) for i in (0, w - 1) for j in (0, h - 1)):
            continue
        if all(ok(x0 + i, y0 + j) for i in range(0, w, 3) for j in range(0, h, 3)) and \
                all(ok(x0 + i, y0 + j) for i in range(w) for j in range(h)):
            trees = sum(1 for i in range(w) for j in range(h) if (x0 + i, y0 + j) in p.world.wild)
            if trees <= wild * w * h:
                return x0, y0
            wooded = wooded or (x0, y0)
    return wooded


# ---------------------------------------------------------------- units (they add to a Plan)

def mine(p, g, patch, cx, exit_="north", belt="transport-belt", width=17, sides="we"):
    """(a) One strip of an ore patch: bands of drills on both sides of east-west belts, nine
    rows apart; the west half flows east and the east half west into the collector on column
    cx (one lane each: a full belt at 15 drills a side). The collector leaves the patch on
    the `exit_` side. Returns counts and the ports."""
    ore, y1, y2 = patch["name"], patch["y1"], patch["y2"]
    half = (width - 3) // 14
    west = east = 0
    rows = []
    for by in range(y1 + 3, y2 - 2, 9):
        nw, end_w = p.mine_band(ore, by, cx - 7 * half, cx - 1, flow="east") if "w" in sides else (0, None)
        ne, end_e = p.mine_band(ore, by, cx + 2, cx + 2 + 7 * half, flow="west") if "e" in sides else (0, None)
        if nw:
            for x in range(end_w[0] + 1, cx):
                p.add(belt, x, by, dir="east")
        if ne:
            for x in range(end_e[0] - 1, cx, -1):
                p.add(belt, x, by, dir="west")
        if nw or ne:
            rows.append(by)
            west, east = west + nw, east + ne
    if not rows:
        return {"drills": 0}
    sign = -1 if exit_ == "north" else 1
    far, edge = (max(rows), y1 - 2) if exit_ == "north" else (min(rows), y2 + 2)
    p.belt([(cx, far), (cx, edge)], item=belt)
    for by in rows:                       # one pole column ties the bands together
        p.add("small-electric-pole", cx - 1, by - 1, optional=True)
        p.add("small-electric-pole", cx - 1, by + 4, optional=True)
    p.add("small-electric-pole", cx - 1, edge, optional=True)
    lane = g.belt(belt) / 2
    rate = min(west * g.drill(ore), lane) + min(east * g.drill(ore), lane)
    return {"drills": west + east, "west": west, "east": east, "ore": ore, "ore_per_min": round(rate),
            "out": [cx, edge + sign], "flow": exit_, "pole": [cx - 1, edge], "rows": rows}


def trunk(p, points, belt="transport-belt", pole_from=None, pole_to=None, last=None):
    """A belt along the polyline `points` (first tile laid = points[0], last = points[-1]),
    diving under what is in the way, with small poles beside it from pole_from to pole_to."""
    points = [tuple(q) for q in points]
    start = points[0]
    path = []
    for i in range(1, len(points)):
        b = points[i]
        turn = heading(b, points[i + 1]) if i + 1 < len(points) else last
        n = len(p.problems)
        p.route(start, b, last=turn, straight=True)
        if len(p.problems) > n:                       # blocked on the line: search around
            del p.problems[n:]
            p.route(start, b, last=turn)
        d = heading(points[i - 1], b)
        x, y = points[i - 1]
        while (x, y) != b:
            path.append((x, y))
            x, y = x + STEP[d][0], y + STEP[d][1]
        if turn and i + 1 < len(points):
            start = (b[0] + STEP[turn][0], b[1] + STEP[turn][1])
    path.append(points[-1])
    if pole_from is None:
        return path
    on, at, placed = set(path), tuple(pole_from), 0
    for t in path:
        if math.dist(at, t) < 5.5:
            continue
        cands = [(t[0] + dx, t[1] + dy) for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (-1, -1), (1, -1), (-1, 1))]
        cands = [c for c in cands if c not in on and p._can(*c) and math.dist(at, c) <= 7.0]
        if cands:
            c = max(cands, key=lambda c: math.dist(at, c))
            p.add("small-electric-pole", *c)
            at, placed = c, placed + 1
    if pole_to is not None and math.dist(at, pole_to) > 0:
        p.wire(at, tuple(pole_to))
    return path


def smelt(p, g, x0, y, n, rows=1, tier="stone-furnace", entry="west", belt="transport-belt", replace=False):
    """(b) A furnace column: n furnaces a row on a three-tile pitch (room for an electric
    furnace), one or two rows with a walkway between them. Rows from the top:

        y      coal belt              y+1    ore belt
        y+2    inserter (ore), long-handed inserter (coal), pole every second slot
        y+3,4  furnace (2x2; an electric furnace takes y+3..5)
        y+6    long-handed inserter: plates from the furnace's second row onto y+8, pole
        y+8    plate belt (flows back to the entry end)
        y+9..11   walkway: builders reach the middle of both rows from here
        y+12..20  the second row, mirrored (plates y+12, ore y+19, coal y+20)

    Ore and coal enter at the `entry` end, run along the first row, turn at the far end and
    come back along the second; the second row's plates join the first's at the entry end,
    where all plates leave. The same inserters serve all three furnace tiers. Returns the ports."""
    width = 3 * n
    X = (lambda x, w=1: x) if entry == "west" else (lambda x, w=1: 2 * x0 + width - 1 - x - (w - 1))
    fwd, back = ("east", "west") if entry == "west" else ("west", "east")
    size = p.size(tier)[0]
    extra = {"replace": True} if replace else {}
    for i in range(n):
        sx = x0 + 3 * i
        for r in range(rows):
            if r == 0:
                fy, iy, oy, d_in, d_out = y + 3, y + 2, y + 6, "south", "south"
            else:
                fy, iy, oy, d_in, d_out = (y + 16 if size == 2 else y + 15), y + 18, y + 14, "north", "north"
            p.add(tier, X(sx, size), fy, **extra)
            if replace:
                continue
            p.add("inserter", X(sx), iy, drop=d_in)
            p.add("long-handed-inserter", X(sx + 1), iy, drop=d_in)
            p.add("long-handed-inserter", X(sx), oy, drop=d_out)
            if i % 2 == 0:
                p.add("small-electric-pole", X(sx + 2), iy)
                p.add("small-electric-pole", X(sx + 2), oy)
                if r and i in (0, (n - 1) // 2 * 2):       # the two rows' poles are eight apart: a link at each end
                    p.add("small-electric-pole", X(sx + 2), y + 10)
    a, b = X(x0), X(x0 + width - 1)
    step = 1 if entry == "west" else -1
    out_x = a - step
    if not replace:
        if rows == 2:
            p.belt([(a, y + 1), (b + step, y + 1), (b + step, y + 19), (a, y + 19)], item=belt)
            p.belt([(a, y), (b + 2 * step, y), (b + 2 * step, y + 20), (a, y + 20)], item=belt)
            # The two rows' output inserters fill the two inner lanes, which face each other: a
            # side-load joined both on one lane and the column gave half its plates (x-chain-01,
            # 2026-12-21: 24 of 36 furnaces output-blocked). The second row comes up beside the
            # first and both enter a splitter whose other output stands blocked: lanes are kept.
            for (mx, my, md), kind in merge_pieces(a, step, y, back):
                p.add(belt.replace("transport-belt", "splitter") if kind == "splitter" else belt, mx, my, dir=md)
            p.belt([(b, y + 12), (a, y + 12)], item=belt)
            p.belt([(b, y + 8), (a, y + 8)], item=belt)
            out_x = a - 2 * step
        else:
            p.belt([(a, y + 1), (b, y + 1)], item=belt)
            p.belt([(a, y), (b, y)], item=belt)
            p.belt([(b, y + 8), (a, y + 8)], item=belt)
    count = n * rows
    return {"furnaces": count, "tier": tier, "n": n, "rows": rows, "entry": entry, "x": x0, "y": y,
            "ore_in": [a - step, y + 1], "coal_in": [a - step, y], "plates_out": [out_x, y + 8],
            "into": fwd, "out_dir": back, "pole": [X(x0 + 2), y + 2],
            "box": [x0 - 3, y, x0 + width + 2, y + (21 if rows == 2 else 9)]}


def merge_pieces(a, step, y, back):
    """The pieces that join a two-row column's plate belts at its entry end, as [((x, y, dir), kind)]:
    the second row's belt (row y+12) turns up the column beside the furnaces, jogs one tile towards
    them and comes back facing `back` on row y+9; a splitter on rows y+8..9 takes it and the first
    row's belt in. Its second output (row y+9) meets no belt, so everything leaves on row y+8 with
    each row on its own lane."""
    fwd = "east" if back == "west" else "west"
    c = a - step
    return [((c, y + 12, "north"), "belt"), ((c, y + 11, "north"), "belt"), ((c, y + 10, fwd), "belt"),
            ((a, y + 10, "north"), "belt"), ((a, y + 9, back), "belt"), ((c, y + 8, back), "splitter")]


def two_lanes(name, dry=False, quiet=False):
    """bin/expand lanes PLAN: rewrite the plate merge of a saved two-row column (the plan's
    x.smelt) to merge_pieces. For plans laid before 2026-12-21, whose merge was a side-load."""
    q = layout.PLANS / f"{name}.json"
    doc = json.loads(q.read_text(encoding="utf-8"))
    sm = (doc.get("x") or {}).get("smelt") or {}
    if sm.get("rows") != 2:
        raise SystemExit(f"{name}: no two-row column (x.smelt)")
    step = 1 if sm["entry"] == "west" else -1
    width = 3 * sm["n"]
    a = sm["x"] if sm["entry"] == "west" else sm["x"] + width - 1
    y, back, c = sm["y"], sm["out_dir"], None
    c = a - step
    old = {(c, y + 8), (c, y + 9), (c, y + 10), (c, y + 11), (c, y + 12), (a, y + 9), (a, y + 10)}
    ents = doc["entities"]
    here = [e for e in ents if (math.floor(e["x"]), math.floor(e["y"])) in old and layout.base(e["item"]) in ("transport-belt", "splitter")]
    if any(layout.base(e["item"]) == "splitter" for e in here):
        if not quiet:
            print(f"{name}: the merge is a splitter already")
        return False
    if len(here) != 5:
        raise SystemExit(f"{name}: expected the 5 belts of the old merge at column x={c}, found {len(here)}")
    tier = here[0]["item"].replace("transport-belt", "")
    taken = [e for e in ents if e not in here and (math.floor(e["x"]), math.floor(e["y"])) in old]
    if taken:
        raise SystemExit(f"{name}: {taken[0]['item']} stands on the merge's ground at ({taken[0]['x']},{taken[0]['y']})")
    new = []
    for (x_, y_, d_), kind in merge_pieces(a, step, y, back):
        if kind == "splitter":
            new.append({"item": tier + "splitter", "x": x_ + 0.5, "y": y_ + 1.0, "dir": d_})
        else:
            new.append({"item": tier + "transport-belt", "x": x_ + 0.5, "y": y_ + 0.5, "dir": d_})
    doc["entities"] = [e for e in ents if e not in here] + new
    if not dry:
        save_plan(q, doc)
    if not quiet:
        print(f"{name}: " + ("(dry) " if dry else "") + f"merge at column x={c}, rows {y + 8}..{y + 12}: 5 belts -> 5 belts and a splitter at ({c},{y + 8})")
    return True


def smelt_rate(g, s, product="iron-plate", ore_in=None, coal_in=None, belt="transport-belt"):
    """Plates a minute of a column: the least of furnaces, ore, coal and the plate belt."""
    per = g.furnace(s["tier"], product)
    limits = {"furnaces": s["furnaces"] * per, "plate belt": g.belt(belt)}
    if ore_in is not None:
        limits["ore"] = ore_in / g.ore_per(product)
    burn = g.coal(s["tier"])
    if coal_in is not None and burn:
        limits["coal"] = coal_in / burn * per
    key = min(limits, key=limits.get)
    return limits[key], key, limits


def supply(p, g, start, direction, chests, item="iron-plate", bar=8, belt="transport-belt", sides=None):
    """(d) Local depot: a belt from `start` along `direction` with a fast inserter and an iron
    chest on both sides of two tiles out of three (poles on the third). Returns the depot
    entries for config/depots.json, the intake a minute and the next free belt tile."""
    dx, dy = STEP[direction]
    sides = sides or (("north", "south") if dx else ("west", "east"))
    x, y = start
    out, j = [], 0
    while len(out) < chests:
        p.add(belt, x, y, dir=direction)
        for side in sides:
            ox, oy = STEP[side]
            if j % 3 == 2:
                p.add("small-electric-pole", x + ox, y + oy)
            elif len(out) < chests:
                p.add("fast-inserter", x + ox, y + oy, drop=side)
                p.add("iron-chest", x + 2 * ox, y + 2 * oy, bar=bar)
                out.append({"item": item, "chest": [x + 2 * ox + 0.5, y + 2 * oy + 0.5],
                            "stand": [x + 3 * ox + 0.5, y + 3 * oy + 0.5]})
        x, y, j = x + dx, y + dy, j + 1
    if j % 3 != 0:      # the last inserters need a pole within reach
        for side in sides:
            p.add("small-electric-pole", x + STEP[side][0], y + STEP[side][1], optional=True)
    return {"depots": out, "intake": round(len(out) * g.inserter("fast-inserter")), "next": [x, y],
            "pole": [start[0] + 2 * dx + STEP[sides[0]][0], start[1] + 2 * dy + STEP[sides[0]][1]]}


def tap(p, g, start, direction, chests, item="iron-plate", bar=8, sides=None):
    """Depot chests along a belt that already stands (or that another plan lays): nothing of
    the belt is laid again. From tile `start` along `direction`, a fast inserter and an iron
    chest on both sides of two tiles out of three, small poles on the third. Returns the depot
    entries for config/depots.json, the intake a minute and a pole to wire to the grid."""
    dx, dy = STEP[direction]
    sides = sides or (("north", "south") if dx else ("west", "east"))
    belts = set(SPLITTER) | {"underground-belt", "fast-underground-belt"}
    x, y = start
    out, j, pole = [], 0, None
    while len(out) < chests and j < 4 * chests + 6:
        here = p.world.solid.get((x, y)) or p.reserved.get((x, y), ("", ""))[1]
        if here not in belts:
            p.problems.append(f"tap: no belt at {x},{y} (found {here or 'nothing'})")
            break
        for side in sides:
            ox, oy = STEP[side]
            if j % 3 == 2:
                if p.add("small-electric-pole", x + ox, y + oy, optional=True):
                    pole = pole or (x + ox, y + oy)
            elif len(out) < chests and here in SPLITTER and all(p._can(x + k * ox, y + k * oy) for k in (1, 2, 3)):
                p.add("fast-inserter", x + ox, y + oy, drop=side)
                p.add("iron-chest", x + 2 * ox, y + 2 * oy, bar=bar)
                out.append({"item": item, "chest": [x + 2 * ox + 0.5, y + 2 * oy + 0.5],
                            "stand": [x + 3 * ox + 0.5, y + 3 * oy + 0.5]})
        x, y, j = x + dx, y + dy, j + 1
    if j % 3 != 0:
        for side in sides:
            if p.add("small-electric-pole", x + STEP[side][0], y + STEP[side][1], optional=True):
                pole = pole or (x + STEP[side][0], y + STEP[side][1])
    return {"depots": out, "intake": round(len(out) * g.inserter("fast-inserter")), "pole": pole, "end": [x, y]}


def tap_unit(name, g, cfg, at, direction, chests=None, item="iron-plate", dry=False, quiet=False, bar=None):
    """plans/NAME.json: a builders' depot row on a standing belt, wired to the nearest standing pole.
    Each chest has its own fast inserter (144/min): a tap at the head of a belt takes first, so
    `chests` is what the builders may take ahead of every consumer downstream; keep it small."""
    lc = {**cfg["link"], **({"bar": bar} if bar else {})}
    p = Plan(name, "")
    t = tap(p, g, tuple(at), direction, lc["chests"] if chests is None else chests, item, lc["bar"])
    home = None
    if t["pole"]:
        # not a pole of this plan's last version: it goes when the new version leaves it out
        standing = [q for q, nme in p.world.solid.items() if nme in ("small-electric-pole", "medium-electric-pole")
                    and q not in p.ignore]
        home = min(standing, key=lambda q: math.dist(q, t["pole"]), default=None)
        if home and math.dist(home, t["pole"]) <= lc["grid_reach"]:
            p.wire(home, t["pole"])
        else:
            p.problems.append(f"tap: no standing pole within {lc['grid_reach']} tiles of {t['pole']}")
    p.depots = t["depots"]
    info = {"kind": "tap", "item": item, "at": list(at), "depot_intake": t["intake"], "chests": len(t["depots"]),
            "bar": lc["bar"], "pole_from": list(home) if home else None, "needs": []}
    p.description = (f"Builders' depot on the standing {item} belt at {tuple(at)} going {direction}: {len(t['depots'])} iron chests "
                     f"({lc['bar']} stacks each) filled by fast inserters, {t['intake']}/min at most; poles wired to the standing pole "
                     f"at {home}. The belt itself is not touched: what the chests do not take runs on. agent/expand.py")
    return p, finish(p, g, info, dry, quiet)


SPLITTER = {"transport-belt": "splitter", "fast-transport-belt": "fast-splitter", "express-transport-belt": "express-splitter"}
BELT_TECH = {"fast-transport-belt": "logistics-2", "express-transport-belt": "logistics-3"}


def array_size(g, belt, furnace, product, lanes, feeders, coal_feeders, depot):
    """(furnaces a lane, width, height) of a smelt array."""
    n = math.ceil(g.belt(belt) / g.ore_per(product) / g.furnace(furnace, product))
    n += n % 2
    station = math.ceil((feeders + coal_feeders) / 2) * 3
    depot = max(depot) if isinstance(depot, (list, tuple)) else depot
    return n, station + 1 + 5 * (n // 2) + 2 + math.ceil(depot * 3 / 2) + 1, 10 * lanes - 3


def array(p, g, x0, y0, lanes, belt="fast-transport-belt", furnace="steel-furnace", product="iron-plate",
          feeders=12, coal_feeders=2, depot=8, bar=8, counts=None, flip=False, plate_belt=None):
    """A smelt array: `lanes` parallel lanes ten rows apart (three free rows between lanes: the
    builders' walkway; a lane is seven rows deep so that every tile is within a builder's reach
    of a walkway). One lane, west to east, rows from its top:

        h0   COAL belt            h1   ORE belt
        h2   inserter (ore) and long-handed inserter (coal) per furnace, poles
        h3,4 furnaces, as many as one full ore belt feeds
        h5   output inserters, poles
        h6   plate belt

    West of the furnaces is the feeder station: chests on row h3 with fast inserters onto the
    ore belt, chests on row h4 with long-handed inserters onto the coal belt: settlers dump
    what they mined there. Drill fields join at the west heads of both belts. East of the
    furnaces the plate belt passes a row of depot chests (inserters on its north side only) and
    goes on east: full chests let the plates through, a blocked trunk stops the lane without a
    jam (a furnace with a full output just waits)."""
    ore = next(k for k, v in PLATE.items() if v == product)
    M = (lambda x, w=1: 2 * x0 - x - (w - 1)) if flip else (lambda x, w=1: x)    # flip: heads at the east end, plates leave west
    fwd = "west" if flip else "east"
    n, width, height = array_size(g, belt, furnace, product, lanes, feeders, coal_feeders, depot)
    station = math.ceil((feeders + coal_feeders) / 2) * 3
    fx0 = x0 + station + 1
    counts = [min(n, c + c % 2) for c in counts] if counts else [n] * lanes     # `counts`: furnaces a lane (less than a full belt)
    out = {"lanes": [], "feeders": [], "depots": [], "furnaces": sum(counts), "furnace": furnace, "belt": belt,
           "box": ([x0 - width, y0 - 3, x0 + 1, y0 + height + 3] if flip else [x0 - 1, y0 - 3, x0 + width, y0 + height + 3]),
           "per_lane": n, "flip": flip}
    for lane in range(lanes):
        r = y0 + 10 * lane
        units = counts[lane] // 2
        xe = fx0 + 5 * units - 1
        p.belt([(M(x0), r), (M(xe), r)], item=belt)
        p.belt([(M(x0), r + 1), (M(xe), r + 1)], item=belt)
        placed = 0
        for j in range(station):
            x = M(x0 + j)
            if j % 3 == 2:
                p.add("small-electric-pole", x, r + 2)
            elif placed < coal_feeders:
                p.add("long-handed-inserter", x, r + 2, drop="north")
                p.add("iron-chest", x, r + 4)
                out["feeders"].append({"item": "coal", "chest": [x + 0.5, r + 4.5], "stand": [x + 0.5, r + 6.5], "lane": lane})
                placed += 1
            elif placed < coal_feeders + feeders:
                p.add("fast-inserter", x, r + 2, drop="north")
                p.add("iron-chest", x, r + 3)
                out["feeders"].append({"item": ore, "chest": [x + 0.5, r + 3.5], "stand": [x + 0.5, r + 5.5], "lane": lane})
                placed += 1
        for k in (2, 5):
            p.add("small-electric-pole", M(fx0 - 1), r + k)
        for u in range(units):
            ux = fx0 + 5 * u
            for fx in (ux, ux + 2):
                p.add(furnace, M(fx, 2), r + 3)
                p.add("inserter", M(fx), r + 2, drop="south")
                p.add("long-handed-inserter", M(fx + 1), r + 2, drop="south")
                p.add("inserter", M(fx), r + 5, drop="south")
            for k in (2, 5):
                p.add("small-electric-pole", M(ux + 4), r + k)
        # the output inserters fill one side of the plate belt only: half a belt carries a lane
        pb = plate_belt or belt
        nd = depot[lane] if isinstance(depot, (list, tuple)) else depot
        p.belt([(M(fx0), r + 6), (M(xe + 1), r + 6)], item=pb)
        if nd:
            dep = supply(p, g, (M(xe + 2), r + 6), fwd, nd, product, bar, pb, sides=("north",))
            out["depots"] += dep["depots"]
        else:
            dep = {"next": [M(xe + 2), r + 6]}
        rate = min(g.belt(belt) / g.ore_per(product), counts[lane] * g.furnace(furnace, product), g.belt(pb) / 2)
        out["lanes"].append({"ore_in": [M(x0 - 1), r + 1], "coal_in": [M(x0 - 1), r], "plates_next": dep["next"],
                             "plates_per_min": round(rate), "pole": [M(fx0 - 1), r + 2], "into": fwd})
    out["gives"] = sum(l["plates_per_min"] for l in out["lanes"])
    out["coal_per_min"] = round(out["furnaces"] * g.coal(furnace), 1)
    out["feeder_per_min"] = round(g.inserter("fast-inserter"))
    out["coal_feeder_per_min"] = round(g.inserter("long-handed-inserter"))
    return out


def array_unit(name, g, cfg, at, lanes, belt, furnace, product="iron-plate", search=False, dry=False, quiet=False):
    """plans/NAME.json: an array at `at` (with `search`: on the free ground closest to it)."""
    p = Plan(name, "")
    ac = cfg["array"]
    side, w, h = array_size(g, belt, furnace, product, lanes, ac["feeders"], ac["coal_feeders"], ac["depot"])
    x, y = at
    if search:
        site = find_site(p, w + 6, h + 6, at, cfg["site_search"], step=4)
        if not site:
            p.problems.append(f"no free {w}x{h} ground within {cfg['site_search']} tiles of {at}")
            return p, None
        x, y = site[0] + 3, site[1] + 3
    a = array(p, g, x, y, lanes, belt, furnace, product, ac["feeders"], ac["coal_feeders"], ac["depot"], cfg["supply"]["bar"])
    standing = [t for t, nme in p.world.solid.items() if nme == "small-electric-pole"]
    pole = a["lanes"][0]["pole"]
    home = min(standing, key=lambda t: math.dist(t, pole), default=None)
    powered = bool(home) and math.dist(home, pole) <= ac["grid_reach"]
    if powered:
        p.wire(home, tuple(pole))
    p.depots = a["depots"]
    info = {"kind": "array", "item": product, "at": [x, y], "array": {k: v for k, v in a.items() if k not in ("feeders", "depots")},
            "gives": {product: a["gives"]}, "limit": "ore fed (drill belts and feeder chests)", "powered": powered,
            "needs": [], "tech": [t for t in (BELT_TECH.get(belt), TIER_TECH.get(furnace)) if t]}
    n_feed = sum(1 for f_ in a["feeders"] if f_["item"] != "coal")
    p.description = (f"Smelt array at ({x},{y}): {lanes} lanes of {side} {furnace} on a {belt} = up to {a['gives']} {product}/min "
                     f"({a['lanes'][0]['plates_per_min']} a lane). Ore: drill belts into the west heads "
                     f"{[l['ore_in'] for l in a['lanes']]} and {n_feed} feeder chests ({a['feeder_per_min']}/min each; a lane's "
                     f"{n_feed // lanes} chests carry {n_feed // lanes * a['feeder_per_min']}/min). Coal {a['coal_per_min']}/min at full work: "
                     f"west heads {[l['coal_in'] for l in a['lanes']]} and {len(a['feeders']) - n_feed} coal feeder chests. "
                     f"Plates: {len(a['depots'])} depot chests, then on east from {[l['plates_next'] for l in a['lanes']]}. agent/expand.py")
    got = finish(p, g, info, dry, quiet, extra={"feeders": a["feeders"]})
    return p, got


def covered(p, patch):
    """Drills of other plans (and standing ones) on the patch: {plan or 'standing': count}."""
    out = {}
    seen = set()
    for t, (plan, item) in p.reserved.items():
        if item == "electric-mining-drill" and patch["x1"] - 2 <= t[0] <= patch["x2"] + 2 and patch["y1"] - 2 <= t[1] <= patch["y2"] + 2:
            out[plan] = out.get(plan, 0) + 1
            seen.add(t)
    n = sum(1 for t, name in p.world.solid.items() if name == "electric-mining-drill" and t not in seen
            and patch["x1"] - 2 <= t[0] <= patch["x2"] + 2 and patch["y1"] - 2 <= t[1] <= patch["y2"] + 2)
    out = {k: v // 9 for k, v in out.items() if v >= 9}
    if n >= 9:
        out["standing"] = n // 9
    return out


def patch_plan(name, g, cfg, patch, dry=False, quiet=False, drop=()):
    """(a) The whole patch in one plan: a band of drills on both sides of a belt every nine rows
    across the full width (seven rows of drills and belt, two rows for the builders: the
    densest field a walking builder can place), every band's belt going east into its own lane
    of a smelt array beside the patch, each lane with as many furnaces as its band's ore
    takes; feeder chests, depot chests, power (the grid when a standing pole is near and has
    the headroom, else solar panels) and a radar."""
    pc = cfg["patch"]
    ore, product = patch["name"], PLATE[patch["name"]]
    furnace = pc["furnace"] if g.researched(TIER_TECH[pc["furnace"]]) else "stone-furnace"
    p = Plan(name, "", reserve={q.stem for q in layout.PLANS.glob("*.json") if q.stem not in drop} if drop else None)
    x1, y1, x2, y2 = patch["x1"], patch["y1"], patch["x2"], patch["y2"]
    others = covered(p, patch)
    # where the array goes decides which way the bands flow: east of the patch, else west, else the nearest free ground
    ok = lambda x, y: p._can(x, y) and (x, y) not in p.world.ore and known(x, y)
    nb = len(range(y1 + 3, y2 - 2, 9))
    side, w, h = array_size(g, pc["belt"], furnace, product, nb, pc["feeders"], pc["coal_feeders"], pc["depot"])
    spot = flip = None
    for flip_, sign in ((False, 1), (True, -1)):
        for gap in (8, 14, 22, 32):
            for dy in (0, -6, 6, -14, 14, -24, 24):
                ax, ay = (x2 + gap if sign > 0 else x1 - gap), y1 + 2 + dy
                xa, xb = (ax - 3, ax + w + 3) if sign > 0 else (ax - w - 3, ax + 3)
                if all(ok(x, y) for x in range(xa, xb, 2) for y in range(ay - 4, ay + h + 4, 2)) and \
                        all(ok(x, y) for x in range(xa, xb) for y in range(ay - 4, ay + h + 4)):
                    spot, flip = (ax, ay), flip_
                    break
            if spot:
                break
        if spot:
            break
    if not spot:
        site = find_site(p, w + 6, h + 8, (x2 + 20 + w // 2, (y1 + y2) // 2), cfg["site_search"], wild=0.05)
        if not site:
            p.problems.append(f"patch {patch['id']}: no free {w}x{h} ground for the array within {cfg['site_search']} tiles")
            return p, None
        spot, flip = (site[0] + 3, site[1] + 4), False
    flow = "west" if flip else "east"
    # the drill field
    p.phase = 2
    bands = []
    for by in range(y1 + 3, y2 - 2, 9):
        run = best = None
        for x in range(x1 - 1, x2 + 3):
            free = x <= x2 + 1 and p._can(x, by) and p._can(x, by - 1)
            if free and run is None:
                run = x
            if not free and run is not None:
                if best is None or x - run > best[1] - best[0]:
                    best = (run, x)
                run = None
        if not best or best[1] - best[0] < 7:
            continue
        n, end = p.mine_band(ore, by, best[0] + 1, best[1], flow=flow)
        if n:
            bands.append({"y": by, "drills": n, "end": end, "ore": min(n * g.drill(ore), g.belt(pc["belt"]))})
    drills = sum(b["drills"] for b in bands)
    tiles = patch.get("tiles") or sum(1 for t, v in p.world.ore.items() if v[0] == ore and x1 <= t[0] <= x2 and y1 <= t[1] <= y2)
    theory, walk = tiles / 12.25, tiles / 15.75
    if drills < cfg.get("min_drills", 8):
        p.problems.append(f"patch {patch['id']}: only {drills} free drill sites"
                          + (f" (drills of {', '.join(f'{k} {v}' for k, v in others.items())} stand or are planned on it)" if others else ""))
        return p, None
    for a, b in zip(bands, bands[1:]):              # one pole line down the west ends of the bands
        pa = min((t for t, i in p.tiles.items() if t[1] == a["y"] - 1 and p.entities[i]["item"] == "small-electric-pole"), default=None)
        pb = min((t for t, i in p.tiles.items() if t[1] == b["y"] - 1 and p.entities[i]["item"] == "small-electric-pole"), default=None)
        if pa and pb:
            p.wire(pa, pb)
    counts = [math.ceil(b["ore"] / g.ore_per(product) / g.furnace(furnace, product)) for b in bands]
    p.phase = 0
    a = array(p, g, spot[0], spot[1], len(bands), pc["belt"], furnace, product, pc["feeders"], pc["coal_feeders"],
              pc["depot"], cfg["supply"]["bar"], counts=counts, flip=flip)
    p.depots = a["depots"]
    p.phase = 1
    for b, lane in zip(bands, a["lanes"]):
        p.route((b["end"][0] + (-1 if flip else 1), b["y"]), tuple(lane["ore_in"]), last=flow)
        lane["ore_per_min"] = round(b["ore"])
        lane["plates_per_min"] = round(min(lane["plates_per_min"], b["ore"] / g.ore_per(product)))
    first = min((t for t, i in p.tiles.items() if t[1] == bands[0]["y"] - 1 and p.entities[i]["item"] == "small-electric-pole"), default=None)
    if first:
        p.wire(tuple(a["lanes"][0]["pole"]), first)
    for la, lb in zip(a["lanes"], a["lanes"][1:]):
        p.wire(tuple(la["pole"]), tuple(lb["pole"]))
    # power and the radar
    pr = protos()
    load = drills * g.watts("electric-mining-drill") + 0.3 * sum(g.watts(e["item"]) for e in p.entities if e["item"].endswith("inserter"))
    radar_w = (pr.get("radar") or {}).get("max_w", 300000)
    panel_w = (pr.get("solar-panel") or {}).get("gen_w") or 60000
    standing = [t for t, nme in p.world.solid.items() if nme == "small-electric-pole"]
    pole = tuple(a["lanes"][0]["pole"])
    home = min(standing, key=lambda t: math.dist(t, pole), default=None)
    head = levels(g, cfg)[2].get("headroom_kw", 0) * 1000
    grid = bool(home) and not solar_ok(math.dist(home, pole), load + radar_w)
    panels = 0 if grid else math.ceil((load + radar_w) / panel_w)
    p.phase = 0
    if grid:
        p.wire(home, pole)
    _, _, fw, fh = solar_box(panels + 1)
    at = find_site(p, fw + 6, fh + 6, (spot[0] + (-w // 2 if flip else w // 2), spot[1] - fh - 6), cfg["site_search"], step=3, wild=0.05)
    field = None
    if at:
        field = solar(p, at[0] + 3, at[1] + 3, panels, radar=True)
        p.wire(pole, tuple(field["pole"]))
    else:
        p.problems.append("no free ground for the solar field and radar")
    plates = sum(l["plates_per_min"] for l in a["lanes"])
    dist = math.dist((patch["cx"], patch["cy"]), (0, -60))
    belts = math.ceil(plates / g.belt("fast-transport-belt"))
    haul = (f"{belts} fast belt(s), {dist:.0f} tiles each" if dist <= pc["belt_haul_max"] else
            f"train ({dist:.0f} tiles: {belts} fast belts would be {belts * dist:,.0f} belt pieces; docs/rail.md)")
    info = {"kind": "patch", "item": product, "patch": patch["id"], "centre": [patch["cx"], patch["cy"]], "ore_amount": patch["amount"],
            "ore_tiles": tiles, "drills_theory": round(theory), "drills_walkable": round(walk), "drills": drills,
            "drills_others": others, "ore_per_min": round(sum(b["ore"] for b in bands)),
            "furnaces_needed": sum(counts), "furnaces": a["furnaces"], "gives": {product: plates},
            "limit": "drills", "array": {k: v for k, v in a.items() if k not in ("feeders", "depots")},
            "power": "grid" if grid else f"{panels} solar panels (day only until accumulators)", "load_kw": round((load + radar_w) / 1000),
            "solar": field, "transport": haul, "distance": round(dist), "needs": [],
            "tech": [t for t in (BELT_TECH.get(pc["belt"]), TIER_TECH.get(furnace)) if t]}
    p.description = (f"Patch {patch['id']} ({ore}, {patch['amount']:,} at ({patch['cx']:.0f},{patch['cy']:.0f})): {drills} drills in "
                     f"{len(bands)} bands (theoretical {theory:.0f} at 12.25 ore tiles a drill, {walk:.0f} with the builders' rows), "
                     f"{round(sum(b['ore'] for b in bands))} ore/min into {a['furnaces']} {furnace} in {len(bands)} lanes at ({spot[0]},{spot[1]}) "
                     f"= {plates} {product}/min; {sum(1 for f_ in a['feeders'] if f_['item'] != 'coal')} ore and "
                     f"{sum(1 for f_ in a['feeders'] if f_['item'] == 'coal')} coal feeder chests (coal {a['coal_per_min']}/min: settlers or a coal belt "
                     f"into the west heads); {len(a['depots'])} depot chests; power: {info['power']} for {info['load_kw']} kW; a radar. "
                     f"Plates go on {flow} from {[l['plates_next'] for l in a['lanes']]}; to the base: {haul}. agent/expand.py")
    return p, finish(p, g, info, dry, quiet, extra={"feeders": a["feeders"]})


def all_patches(save=False, ore="iron-ore", quiet=False, limit=None, drop=()):
    """A patch plan for every patch of `ore` in the atlas that no x-patch plan covers yet,
    richest first. Returns [(name, info)] and the reasons for the patches left out."""
    g, cfg = Game(), config()
    have = []
    for q in layout.PLANS.glob("x-patch-*.json"):
        x = json.loads(q.read_text(encoding="utf-8")).get("x") or {}
        if x.get("centre"):
            have.append(x["centre"])
    made, left = [], []
    for patch in sorted((r for r in patches() if r["name"] == ore), key=lambda r: -r["amount"]):
        if any(math.dist(c, (patch["cx"], patch["cy"])) < 40 for c in have):
            continue
        if limit is not None and len(made) >= limit:
            break
        name = next_name("patch")
        p, info = patch_plan(name, g, cfg, patch, dry=not save, quiet=True, drop=drop)
        if info:
            made.append((name, info))
        else:
            left.append("; ".join(p.problems[:2]))
        if not save and info:
            left.append("(dry run: later patches are laid as if this one were not there)")
    return made, left


def patch_row(name, i):
    return (f"{name:11} patch {i['patch']:>3} ({i['centre'][0]:5.0f},{i['centre'][1]:5.0f}) ore {i['ore_amount']:>10,}  "
            f"drills max {i['drills_theory']:>3} / walkable {i['drills_walkable']:>3} / planned {i['drills']:>3}"
            + (f" (+{sum(i['drills_others'].values())} of other plans)" if i["drills_others"] else "")
            + f"  ore {i['ore_per_min']:>5}/min  furnaces {i['furnaces']:>3} (need {i['furnaces_needed']})  plates {sum(i['gives'].values()):>5}/min  "
            f"{i['transport']}  | {i['entities']} entities, iron {i['iron']:,}, copper {i['copper']:,}, {i['power']}")


def builders_need(g, status, builders=None):
    """Iron plates a minute the builders take: workers x entities a worker a minute x iron an entity."""
    b = status.get("build", {})
    workers = builders or b.get("workers") or 1
    rate = (status.get("rate") or 0) / max(1, b.get("workers") or 1)
    per_entity = b.get("iron_left", 0) / max(1, b.get("entities_left", 1))
    return workers * rate * per_entity


# ---------------------------------------------------------------- plans

def next_name(kind):
    used = set()
    for q in layout.PLANS.glob(f"x-{kind}-*.json"):
        tail = q.stem.split("-")[2]
        if tail.isdigit():
            used.add(int(tail))
    n = 1
    while n in used:
        n += 1
    return f"x-{kind}-{n:02d}"


def finish(p, g, info, dry=False, quiet=False, extra=None):
    """Bill, cost, save. `info` goes into the plan file under "x"."""
    c = cost(g, p)
    info = {**info, **c}
    p.problems += fuel_problems(p.entities, info)
    if p.problems:
        if not quiet:
            print(f"{p.name}: cannot lay this out:\n  " + "\n  ".join(p.problems[:12]))
        return None
    meta = {"x": info, **(extra or {})}
    if getattr(p, "depots", None):
        meta["depots"] = p.depots
    if not dry:
        p.save(**meta)
    p.info = info
    return info


def chain(name, g, cfg, patch, cx, hub, column=0, lane=0, tier=None, dry=False, quiet=False, plan=None):
    """Mine strip -> ore trunk -> furnace column at a hub -> local depot, as one plan: its
    iron cost against its plates a minute is the payback the scheduler ranks by."""
    ore = patch["name"]
    product = PLATE[ore]
    tier = tier or layout.best_tier("stone-furnace")     # the best researched furnace (layout.TIER_CHAINS)
    belt = cfg["belt"]
    p = plan or Plan(name, "")
    own = hub.get("fuel") == "chest"          # a cell: nothing of another plan is used
    y = hub["y"] + column * hub["pitch"]
    coal = hub.get("coal") or {}
    burn = g.coal(tier)
    per = g.furnace(tier, product)
    n = hub["slots"]
    rows = hub["rows"]
    if burn and coal.get("spare"):          # no more furnaces than the coal feeds
        fit = int(coal["spare"] / burn)
        while rows * n > fit and n > 4:
            n -= 1
    # phase 0: the column, its coal and the depot (they stand before any ore arrives)
    p.phase = 0
    s = smelt(p, g, hub["x"], y, n, rows, tier, hub["entry"], belt)
    fuel = None
    if burn and own:
        # Fuel chest: workers bring coal or wood; a fast inserter puts it on the coal belt.
        cx_, cy_ = s["coal_in"]
        back = -1 if s["into"] == "east" else 1
        p.add(belt, cx_, cy_, dir=s["into"])
        p.add("fast-inserter", cx_ + back, cy_, drop=s["into"])
        p.add("iron-chest", cx_ + 2 * back, cy_)
        p.add("small-electric-pole", cx_ + back, cy_ - 1)
        p.wire((cx_ + back, cy_ - 1), tuple(s["pole"]))
        fuel = [cx_ + 2 * back + 0.5, cy_ + 0.5]
    elif burn:
        p.route(tuple(coal["from"]), tuple(s["coal_in"]), last=s["into"])
    standing = {t for t, nme in p.world.solid.items() if nme == "small-electric-pole"}
    home = None
    if not own:
        home = nearest_pole(p, *s["pole"])
    elif hub.get("power") in ("auto", "grid") and standing:
        near = min(standing, key=lambda t: math.dist(t, s["pole"]))
        # a pole line to the grid unless the unit is remote and small (solar_ok, decided below with its load)
        if math.dist(near, s["pole"]) <= cfg["grid_reach"] or not solar_ok(math.dist(near, s["pole"]), 0):
            home = near
    if home:
        p.wire(home, tuple(s["pole"]))
    k = cfg["supply"]["chests_max"]
    dep = supply(p, g, tuple(s["plates_out"]), s["out_dir"], k, product, cfg["supply"]["bar"], belt)
    p.depots = dep["depots"]
    p.wire(tuple(s["pole"]), tuple(dep["pole"]))
    # phase 2 first (the trunk needs the mine's port), saved in phase order
    p.phase = 2
    exit_ = "north" if y < patch["y1"] else "south"
    m = mine(p, g, patch, cx, exit_, belt, cfg["strip"], hub.get("sides", "we"))
    if not m["drills"]:
        p.problems.append(f"no drill site in the strip at x={cx} of patch {patch['id']}")
        return p, finish(p, g, {}, dry, quiet)
    p.phase = 1
    tx = hub["trunk_x"] - (0 if own else 3 * lane)
    sign = -1 if exit_ == "north" else 1
    row = m["out"][1] + sign * (3 + 3 * lane)
    oy = s["ore_in"][1]
    pts = [tuple(m["out"]), (m["out"][0], row), (tx, row), (tx, oy), tuple(s["ore_in"])]
    if tx == m["out"][0]:
        pts = [tuple(m["out"]), (tx, oy), tuple(s["ore_in"])]
    path = trunk(p, pts, belt, last=s["into"])
    # poles: from the column out to the mine (the grid end first)
    trunk_poles(p, path[::-1], tuple(s["pole"]), tuple(m["pole"]))
    rate, why, limits = smelt_rate(g, s, product, ore_in=m["ore_per_min"],
                                   coal_in=coal.get("spare") if burn and not own else None, belt=belt)
    field = None
    if own:
        pr = protos()
        load = (m["drills"] * g.watts("electric-mining-drill")
                + 0.3 * sum(g.watts(e["item"]) for e in p.entities if e["item"].endswith("inserter")))
        radar_w = (pr.get("radar") or {}).get("max_w", 300000)
        on_grid = bool(home)
        if not on_grid and solar_ok(9e9, load + radar_w):
            panels = math.ceil((load + radar_w) / ((pr.get("solar-panel") or {}).get("gen_w") or 60000))
        else:
            panels = 0
        p.phase = 0
        _, _, fw, fh = solar_box(panels + 1)
        at = find_site(p, fw + 2, fh + 2, (s["x"] + 3 * s["n"] // 2, y - fh if exit_ == "north" else y + 21 + fh),
                       cfg["site_search"], step=3)
        if at:
            field = solar(p, at[0] + 1, at[1] + 1, panels, radar=True)
            p.wire(tuple(s["pole"]), tuple(field["pole"]))
            field["kw"] = round(panels * ((pr.get("solar-panel") or {}).get("gen_w") or 60000) / 1000)
            field["load_kw"] = round((load + radar_w) / 1000)
            field["grid"] = on_grid
        else:
            p.problems.append("no free ground for the solar field")
    dist_, nest_ = nest_dist(patch["cx"], patch["cy"], nests()) if own else (patch["nest_dist"] or 9999, None)
    info = {"kind": "cell" if own else "chain", "fuel_chest": fuel, "solar": field,
            "fuel_source": "belt" if burn and not own and coal.get("from") else ("electric" if not burn else "chest"),
            "fuel": (f"{s['furnaces'] * burn:.0f} coal/min (or twice as much wood) carried by workers into the fuel chest"
                     if fuel else None), "item": product, "patch": patch["id"], "strip": cx, "hub": hub["name"], "column": column,
            "lane": lane, "gives": {product: round(rate)}, "limit": why,
            "limits": {k_: round(v) for k_, v in limits.items()}, "mine": m, "smelt": s,
            "coal_per_min": round(s["furnaces"] * burn, 1), "depot_intake": dep["intake"],
            "plates_next": dep["next"], "trunk_tiles": len(path),
            "needs": list(coal.get("needs", [])) if burn and not own else [],
            "nest_dist": round(dist_)}
    if info["nest_dist"] < cfg["nest_block"]:
        info["warn"] = f"nest {info['nest_dist']} tiles from the patch: bin/assault it first"
    p.description = (f"Expansion {'cell' if own else 'chain'}: {m['drills']} drills on {ore} patch {patch['id']} (strip x={cx}), "
                     f"{len(path)} tiles of ore belt to {s['furnaces']} {tier} at ({hub['x']},{y}), "
                     f"{len(dep['depots'])} local depot chests from ({dep['depots'][0]['chest'][0]},{dep['depots'][0]['chest'][1]}): "
                     f"+{rate:.0f} {product}/min (limit: {why})."
                     + (f" Fuel: {info['fuel']}; fuel chest at ({fuel[0]},{fuel[1]})." if fuel else "")
                     + (f" Power: {field['panels']} solar panels ({field['kw']} kW by day for {field['load_kw']} kW) and a radar."
                        if field and field["panels"] else " Power: the grid; a radar." if field else "")
                     + " agent/expand.py")
    done = finish(p, g, info, dry, quiet)
    if done and not dry and len(p.depots) >= 4:
        # the builders take a share through a splitter, never every plate (share())
        _, done, problems = share(name, quiet=quiet)
        for msg in problems:
            print("  !! " + msg)
    return p, done


def trunk_poles(p, path, pole_from, pole_to):
    on, at = set(path), tuple(pole_from)
    for t in path:
        if math.dist(at, t) < 5.5:
            continue
        cands = [(t[0] + dx, t[1] + dy) for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (-1, -1), (1, -1), (-1, 1))]
        cands = [c for c in cands if c not in on and p._can(*c) and math.dist(at, c) <= 7.0]
        if cands:
            c = max(cands, key=lambda c: math.dist(at, c))
            p.add("small-electric-pole", *c)
            at = c
    if math.dist(at, pole_to) > 7.0:
        p.wire(at, tuple(pole_to))
    return at


def graph_line(name, info):
    """The config/plan-graph.json entry of a unit (the scheduler ranks `gives` by payback)."""
    rec = {"class": "supply" if info.get("gives") else "expansion"}
    if info.get("needs"):
        rec["needs"] = info["needs"]
    tech = TIER_TECH.get((info.get("smelt") or {}).get("tier"))
    if tech or info.get("tech"):
        rec["tech"] = info.get("tech") or [tech]
    if info.get("gives"):
        rec["gives"] = info["gives"]
        rec["by"] = ("electric-mining-drill" if info.get("mine") or info.get("kind") == "plant" else (info.get("array") or {}).get("furnace")
                     or info.get("smelt", {}).get("tier", "stone-furnace"))
    gain = sum(info.get("gives", {}).values())
    rec["note"] = (f"bin/expand {info.get('kind')}: {info['entities']} entities, iron {info['iron']}, {info['kw']} kW"
                   + (f", payback {(info['iron'] + info['copper']) / gain:.1f} min" if gain else ""))
    return f'  "{name}": {json.dumps(rec, ensure_ascii=False)},'


def report(name, info):
    gain = sum(info.get("gives", {}).values())
    line = f"{name}: {info['entities']} entities, iron {info['iron']:,}, copper {info['copper']:,}, {info['kw']:,} kW"
    if gain:
        line += (f"; +{gain}/min {'/'.join(info['gives'])} (limit: {info.get('limit', '-')})"
                 f" = {gain / info['entities']:.2f}/min per entity, {gain / max(1, info['iron']) * 1000:.0f}/min per 1,000 iron,"
                 f" payback {(info['iron'] + info['copper']) / gain:.1f} min")
    return line


# ---------------------------------------------------------------- the expander

def protos():
    """Generator and radar watts the power agent cached from the game's prototypes."""
    try:
        return json.loads((RUNTIME / "power-protos.json").read_text(encoding="utf-8"))["entities"]
    except (OSError, ValueError, KeyError):
        return {}


def nests(db=None):
    """Nests known now (bin/threat's last list and the spawners in world.db), not the atlas's older copy."""
    try:
        from . import atlas
        return atlas.nests(db or sqlite3.connect(f"file:{DB}?mode=ro", uri=True))
    except Exception:
        return []


def nest_dist(x, y, ns):
    best = min(ns, key=lambda n: math.dist((x, y), (n["x"], n["y"])), default=None)
    return (math.dist((x, y), (best["x"], best["y"])), best) if best else (9999, None)


def solar_box(slots):
    cols = max(1, math.ceil(math.sqrt(slots / 4.7)))
    rows = math.ceil(slots / (2 * cols))
    return cols, rows, 7 * cols, 3 * rows + 3 * ((rows - 1) // 2)


def solar(p, x0, y0, panels, radar=False):
    """Own power: solar panels in pairs with a small pole between each pair (7 x 3 tiles a
    pair), three free rows after every second row of panels for the builders to stand on; the first
    slot is a radar when asked. No accumulators: the unit works by day."""
    slots = panels + (1 if radar else 0)
    cols, rows, w, h = solar_box(slots)
    k = 0
    for r in range(rows):
        for c in range(cols):
            used = False
            for dx in (0, 4):
                if k < slots:
                    p.add("radar" if radar and k == 0 else "solar-panel", x0 + 7 * c + dx, y0 + 3 * r + 3 * (r // 2))
                    k, used = k + 1, True
            if used:
                p.add("small-electric-pole", x0 + 7 * c + 3, y0 + 3 * r + 3 * (r // 2) + 1)
    return {"panels": panels, "radar": radar, "box": [x0, y0, x0 + w, y0 + h], "pole": [x0 + 3, y0 + 1]}


def drill_sites(p, patch, cx, width=17, sides="we"):
    """Drills mine() would place in the strip (the same test as Plan.mine_band), without placing."""
    ore, half, n = patch["name"], (width - 3) // 14, 0
    for by in range(patch["y1"] + 3, patch["y2"] - 2, 9):
        for ux in (list(range(cx - 7 * half, cx - 6, 7)) if "w" in sides else []) + \
                (list(range(cx + 2, cx + 2 + 7 * half - 5, 7)) if "e" in sides else []):
            for dx in (0, 3):
                for dy in (-3, 1):
                    x, y = ux + dx, by + dy
                    area = [p.world.ore.get((x + i, y + j), ("",))[0] for i in range(-1, 4) for j in range(-1, 4)]
                    if area.count(ore) >= 8 and not any(a and a != ore for a in area) and \
                            all(p._can(x + i, y + j) for i in range(3) for j in range(3)):
                        n += 1
    return n


def strip_clear(p, patch, cx, width=17, sides="we"):
    """No other plan's entity (a turret, a pole line) on the collector column or the band rows."""
    half = width // 2 - 1
    lo, hi = (cx - half if "w" in sides else cx - 1), (cx + half if "e" in sides else cx + 1)
    tiles = [(cx, y) for y in range(patch["y1"] - 3, patch["y2"] - 2)]
    tiles += [(x, by - k) for by in range(patch["y1"] + 3, patch["y2"] - 2, 9) for x in range(lo, hi + 1) for k in (0, 1)]
    return all(t not in p.reserved and (t not in p.world.solid or t in p.world.wild) for t in tiles)


def cell_site(p, patch, cx, n, lane=0):
    """Where the furnace column of a cell stands: beside the patch, north or south of it, on
    ground free of ore, water, buildings and every other plan (two tiles of clearance)."""
    ok = lambda x, y: p._can(x, y) and (x, y) not in p.world.ore
    w = 3 * n
    for exit_, y in (("north", patch["y1"] - 30 - 3 * lane), ("south", patch["y2"] + 9 + 3 * lane)):
        for dx in (-w // 2, 4, -w - 2, -w // 2 - 24, -w // 2 + 24, 28, -w - 26):
            x0 = cx + dx
            if abs(cx - (x0 - 18)) < 3:
                continue
            box = (x0 - 22, y - 3, x0 + w + 5, y + 23)
            if all(ok(x, yy) for x in (box[0], box[2] - 1) for yy in (box[1], box[3] - 1)) and \
                    all(ok(x, yy) for x in range(box[0], box[2]) for yy in range(box[1], box[3])):
                return x0, y, exit_
    return None


def cell(name, g, cfg, patch, cx, tier=None, power="auto", dry=False, quiet=False, headroom_kw=0):
    """A self-contained cell at the ore: mine strip, furnace column beside the patch, fuel
    chest, local depot, own solar field with a radar. Depends on no other plan."""
    probe = Plan(name, "")
    tier = tier or ("electric-furnace" if g.researched(TIER_TECH["electric-furnace"]) else "stone-furnace")
    product = PLATE[patch["name"]]
    best = (0, cx, "we")
    for sides in ("we", "e", "w"):          # both halves first; one half where a plan (a turret) is in the way
        for shift in range(-8, 9):
            c = cx + shift
            if strip_clear(probe, patch, c, cfg["strip"], sides):
                n_ = drill_sites(probe, patch, c, cfg["strip"], sides)
                if n_ > best[0]:
                    best = (n_, c, sides)
        if best[0] >= cfg.get("min_drills", 8):
            break
    drills, cx, sides = best
    if drills < cfg.get("min_drills", 8):
        probe.problems.append(f"only {drills} drill sites in the strip at x={cx} of patch {patch['id']}")
        return probe, None
    ore_rate = min(drills * g.drill(patch["name"]), g.belt(cfg["belt"]))
    furnaces = math.ceil(ore_rate / g.ore_per(product) / g.furnace(tier, product))
    n = max(4, min(24, math.ceil(furnaces / 2)))
    site = lane = None
    for lane in range(4):       # the trunk's east-west row: three rows further out while another plan's belt is there
        if all(probe._can(cx + i, patch["y1"] - 6 - 3 * lane) for i in range(-6, 7)):
            site = cell_site(probe, patch, cx, n, lane)
            if site:
                break
    if not site:
        probe.problems.append(f"no free ground for a {n}x2 furnace column beside patch {patch['id']} (strip x={cx})")
        return probe, None
    x0, y, _ = site
    hub = {"name": "cell", "x": x0, "y": y, "slots": n, "rows": 2, "entry": "west", "pitch": 0, "trunk_x": x0 - 18,
           "fuel": "chest", "power": power, "headroom_kw": headroom_kw}
    hub["sides"] = sides
    return chain(name, g, cfg, patch, cx, hub, lane=lane, tier=tier, dry=dry, quiet=quiet, plan=probe)


def radar_sites(p, cfg, k=1, db=None):
    """Radar spots on the edge of the charted map that reveal the most chunks no standing or
    planned radar will reach: [(new chunks, x, y)] of the top-left tile of the solar field."""
    db = db or sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        charted = {(cx, cy) for cx, cy in db.execute("select cx, cy from charted")}
    except sqlite3.OperationalError:
        return []
    reach = cfg["radar"]["sector"] // 2
    have = {(t[0] // 32, t[1] // 32) for t, name in p.world.solid.items() if name == "radar"}
    have |= {(t[0] // 32, t[1] // 32) for t, v in p.reserved.items() if v[1] == "radar"}
    covered = set(charted)
    for cx, cy in have:
        covered |= {(cx + i, cy + j) for i in range(-reach, reach + 1) for j in range(-reach, reach + 1)}
    ns = nests(db)
    edge = [c for c in charted if any((c[0] + i, c[1] + j) not in charted for i in (-1, 0, 1) for j in (-1, 0, 1))]
    slots = cfg["radar"]["panels"] + 1
    _, _, w, h = solar_box(slots)
    out = []
    for _ in range(k):
        best = None
        for c in edge:
            new = sum(1 for i in range(-reach, reach + 1) for j in range(-reach, reach + 1)
                      if (c[0] + i, c[1] + j) not in covered)
            if new and (best is None or new > best[0]):
                x, y = c[0] * 32 + 16, c[1] * 32 + 16
                if nest_dist(x, y, ns)[0] < cfg["nest_guard"]:
                    continue
                site = find_site(p, w + 2, h + 2, (x, y), 12, step=3)
                if site:
                    best = (new, site[0] + 1, site[1] + 1, c)
        if not best:
            break
        out.append(best[:3])
        c = best[3]
        covered |= {(c[0] + i, c[1] + j) for i in range(-reach, reach + 1) for j in range(-reach, reach + 1)}
    return out


def radar_unit(name, g, cfg, at=None, dry=False, quiet=False):
    """A radar with its own solar panels at the edge of the charted map (or at `at`)."""
    p = Plan(name, "")
    if at is None:
        sites = radar_sites(p, cfg, 1)
        if not sites:
            p.problems.append("no radar site on the charted edge (free ground, 120 tiles from nests) reveals a new chunk")
            return p, None
        new, x, y = sites[0]
    else:
        new, (x, y) = None, at
    f = solar(p, x, y, cfg["radar"]["panels"], radar=True)
    pr = protos()
    secs = cfg["radar"]["sector"] ** 2
    info = {"kind": "radar", "at": [x, y], "new_chunks": new, "solar": f, "needs": [],
            "radar_kw": (pr.get("radar") or {}).get("max_w", 0) / 1000,
            "solar_kw": f["panels"] * (pr.get("solar-panel") or {}).get("gen_w", 0) / 1000}
    p.description = (f"Radar with {f['panels']} solar panels at ({x},{y}), on the edge of the charted map"
                     + (f": {new} chunks no other radar reaches (of the {secs} it scans)" if new else "")
                     + ". Works by day (no accumulators yet). agent/expand.py")
    return p, finish(p, g, info, dry, quiet)


def candidates(g, cfg, only=None, tier=None, quiet=True, headroom_kw=0):
    """Every cell that can be generated now, shortest resource first and by payback; and what
    cannot, with the reason. [(payback, patch, strip column, info)]"""
    out, blocked = [], []
    probe = Plan("x-probe", "")
    ns = nests()
    for patch in sorted(patches(), key=lambda r: -r["amount"]):
        ore = patch["name"]
        if ore not in ("iron-ore", "copper-ore") or (only and PLATE[ore] != only):
            continue
        free = [cx for cx in strips(patch, cfg["strip"]) if claimed(probe, patch, cx, cfg["strip"]) < 4]
        if not free:
            blocked.append(f"{ore} patch {patch['id']} ({patch['cx']:.0f},{patch['cy']:.0f}): every strip has drills of a plan")
            continue
        done = False
        for cx in free:
            p, info = cell("x-probe", g, cfg, patch, cx, tier=tier, dry=True, quiet=True, headroom_kw=headroom_kw)
            if not info:
                blocked.append(f"{ore} patch {patch['id']} strip x={cx}: {'; '.join(p.problems[:2])}")
                continue
            gain = sum(info["gives"].values())
            dist, nest = nest_dist(patch["cx"], patch["cy"], ns)
            extra = cfg["guard_iron"] if dist < cfg["nest_guard"] else 0
            info["payback"] = round((info["iron"] + info["copper"] + extra) / gain, 1)
            out.append((info["payback"], patch, cx, info))
            done = True
            break       # one candidate a patch: the next strip is looked at after this one is saved
    short = shortage()
    out.sort(key=lambda c: (-(short.get(c[3]["item"], 1) > 1), -round(short.get(c[3]["item"], 1), 1) if only is None else 0, c[0]))
    return out, blocked


def flows(db=None):
    """Latest made/used per minute of every sampled item, and (time, tick) pairs for the UPS."""
    try:
        db = db or sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        last = db.execute("select max(time) from sample").fetchone()[0]
        rows = db.execute("select key, avg(value) from sample where time > ? group by key", (last - 300,)).fetchall()
        ticks = db.execute("select min(time), min(tick), max(time), max(tick) from sample where time > ?", (last - 600,)).fetchone()
    except (sqlite3.OperationalError, TypeError):
        return {}, None
    return dict(rows), ticks


def shortage():
    """used / made of each plate over the last five minutes (above 1: the rows eat more than arrives)."""
    f, _ = flows()
    return {i: f.get(f"used:{i}", 0) / max(1.0, f.get(f"made:{i}", 0)) for i in ("iron-plate", "copper-plate")}


def levels(g, cfg, d=None, rows=None):
    """The five constraints in rank order: [{n, name, binding, text}] (see docs/expand.md)."""
    d = d or state(g, cfg)
    if rows is None:
        rows, _, _ = targets(g, cfg)
    a = {r["factor"]: r for r in rows if r["level"] == "A"}
    out = []
    ups = d["ups"]
    machines = a[100]["furnaces"] + a[100]["assemblers"] + a[100]["drills_no_bonus"]
    out.append({"n": 1, "name": "server UPS", "binding": bool(ups and ups < cfg["ups_min"]),
                "text": f"{'%.1f' % ups if ups else '?'} ticks/s (10 min of samples; below {cfg['ups_min']} nothing new is placed); "
                        f"{d['entities']} entities of ours scanned; 100x at level A = {machines:,.0f} machines"})
    o = d["ore"]["iron-ore"]
    need10 = a[10]["raw"].get("iron-ore", 0)
    out.append({"n": 2, "name": "ore charted", "binding": o["max_per_min"] < need10,
                "text": f"charted iron sites give {o['max_per_min']:,.0f}/min at most, 10x needs {need10:,.0f}: "
                        f"one pick in {cfg['radar']['every']} is a radar unit while this holds"})
    pw = d["power"]
    head = (pw["capacity_mw"] - pw["used_mw"]) * 1000
    out.append({"n": 3, "name": "electric power", "binding": head < cfg["power_reserve"] * pw["capacity_mw"] * 1000,
                "headroom_kw": head,
                "text": f"{pw['used_mw']:.1f} of {pw['capacity_mw']:.1f} MW used; a cell takes the grid only when a standing "
                        f"pole is within {cfg['grid_reach']} tiles and the headroom covers it, else it brings solar panels"})
    out.append({"n": 4, "name": "plan throughput", "binding": False,
                "text": f"one cell is generated in 1-2 s; `next` stops after {cfg['next_seconds']} s"})
    r = d["research"]
    out.append({"n": 5, "name": "research gates", "binding": not r.get("advanced-material-processing-2"),
                "text": "furnace tier " + ("electric (no fuel)" if r.get("advanced-material-processing-2") else
                                           "stone (fuel brought by workers) until advanced-material-processing-2")
                        + "; " + ", ".join(k for k, v in r.items() if not v) + " missing"})
    return out


def next_units(k=1, save=False, only=None, quiet=False):
    """The k next units by the constraint order: nothing while the server is slow (1); every
    cfg.radar.every-th pick a radar while charted ore is short (2), and whenever no cell can be
    placed; cells bring their own power when the grid has none to give (3); stop at the time
    budget (4); furnace tier by research (5). Among cells: the plate the rows are shortest of
    first, then payback. Returns [(name, info)]."""
    g, cfg = Game(), config()
    t0 = time.time()
    lv = levels(g, cfg)
    say = (lambda *a: None) if quiet else print
    if lv[0]["binding"]:
        say("  1 server UPS is binding: " + lv[0]["text"])
        return []
    made = []
    for j in range(k):
        if time.time() - t0 > cfg["next_seconds"]:
            say(f"  4 time budget of {cfg['next_seconds']} s used up after {len(made)} units")
            break
        cands = []
        want_radar = lv[1]["binding"] and only is None and j % cfg["radar"]["every"] == cfg["radar"]["every"] - 1
        if not want_radar:
            cands, blocked = candidates(g, cfg, only, headroom_kw=lv[2].get("headroom_kw", 0))
            if not cands:
                for b in blocked:
                    say("  blocked: " + b)
        if cands:
            _, patch, cx, probe = cands[0]
            name = next_name(probe["item"].split("-")[0])
            p, info = cell(name, g, cfg, patch, cx, dry=not save, quiet=quiet, headroom_kw=lv[2].get("headroom_kw", 0))
        elif only is None:
            name = next_name("radar")
            p, info = radar_unit(name, g, cfg, dry=not save, quiet=quiet)
            if info:
                info["why"] = "2 ore charted" if want_radar else "2 ore charted: no free ore strip is left on the map"
        else:
            info = None
        if not info:
            break
        made.append((name, info))
        if not save:      # a dry run cannot reserve its ground for the next pick
            if k > 1:
                say("  (dry run: only the first pick is shown; --save writes it so that the next can be placed)")
            break
    return made


def tick(state, keep=None, log=print):
    """For the director, every 10 minutes: keep at least `keep` expansion units queued.
    Writes plans/x-*.json only. Returns the names it made (the caller pins or queues them)."""
    now = time.time()
    if now < state.get("expand_next", 0):
        return []
    state["expand_next"] = now + 600
    keep = keep or config()["keep"]
    waiting = state.get("expand_waiting")      # callable: names of x- plans not built yet
    open_ = len(waiting()) if callable(waiting) else 0
    made = next_units(max(0, keep - open_), save=True, quiet=True) if open_ < keep else []
    for name, info in made:
        log("expand: " + report(name, info))
    return [name for name, _ in made]


# ---------------------------------------------------------------- targets and status

def targets(g, cfg, by="iron"):
    """Rows for 1x / 10x / 100x. The anchor is today's iron plate income (or today's science);
    everything else follows from the recipes at each technology level of agent/scale.py."""
    sc = g.scale
    f, _ = flows()
    base = cfg["scale"].get("base") or {}      # "the present" the factors multiply: fixed, so the target does not move
    iron_now = base.get("iron-plate") or f.get("made:iron-plate", 0)
    spm_now = base.get("science") or f.get("made:science", 0) or f.get("used:automation-science-pack", 0)
    tr, cell = cfg["train"], cfg["cell"]
    out = []
    for factor in cfg["scale"]["factors"]:
        for key, level in sc.LEVELS.items():
            one = sc.summary(g.d, 60, level)
            ore60 = one["raw"].get("iron-ore", 0) * 60
            spm = iron_now * factor / ore60 * 60 if by == "iron" else spm_now * factor
            s = sc.summary(g.d, spm, level)
            raw = {k: v * 60 for k, v in s["raw"].items()}
            machines = {}
            for name, m, per_min, count, prod in s["rows"]:
                machines[m] = machines.get(m, 0) + math.ceil(count - 1e-9)
            per_pack = {}
            for pack in sc.PACKS:
                rows = sc.summary(g.d, spm, level, packs=[pack])["rows"]
                per_pack[sc.SHORT.get(pack, pack)] = sum(math.ceil(c - 1e-9) for _, m, _, c, _ in rows if m.startswith("assembling"))
            furnaces = sum(n for m, n in machines.items() if m.endswith("furnace"))
            assemblers = sum(n for m, n in machines.items() if m.startswith("assembling"))
            plates = sum(s["items"].get(i, 0) * 60 for i in ("iron-plate", "copper-plate", "steel-plate", "stone-brick"))
            haul = tr["haul_tiles"].get(str(factor), 0)
            trip = 2 * haul / tr["tiles_per_s"] / 60 + 2 * tr["stop_s"] / 60 if haul else 0
            trains = math.ceil(plates * trip / (tr["wagons"] * tr["wagon_stacks"] * tr["stack"])) if haul else 0
            cells = math.ceil((assemblers + machines.get("chemical-plant", 0) + machines.get("oil-refinery", 0)) / cell["machines"])
            drills0 = {k: v * 60 / g.drill(k, 0) for k, v in s["raw"].items() if k in ORES}
            out.append({"factor": factor, "level": key, "spm": spm, "raw": raw, "furnaces": furnaces,
                        "assemblers": assemblers, "per_pack": per_pack, "labs": math.ceil(s["labs"]),
                        "mw": s["watts"] / 1e6, "beacons": round(s["beacons"]), "crude_s": s["raw"].get("crude-oil", 0),
                        "drills": sum(s["drills"].values()), "drills_no_bonus": sum(drills0.values()),
                        "mining_bonus": level["mining"], "trains": trains, "roboports": cells * cell["roboports"],
                        "cells": cells, "fuel_coal": s["coal_fuel"] * 60, "boiler_coal": s["watts"] / g.d.coal_joules * 60})
    return out, iron_now, spm_now


LEVEL_NEEDS = {"A": [], "B": ["research-speed-2", "productivity-module", "mining-productivity-1"],
               "C": ["automation-3", "productivity-module-3", "mining-productivity-3"],
               "D": ["effect-transmission", "speed-module-3", "advanced-material-processing-2"]}


def print_targets(by="iron"):
    g, cfg = Game(), config()
    rows, iron_now, spm_now = targets(g, cfg, by)
    print(f"1x = {iron_now:.0f} iron plates/min, {spm_now:.0f} science/min (config/expand.json scale.base). Anchor: {by}. All seven packs at the same rate; "
          f"levels are agent/scale.py's (A assembler 2 + steel furnace, B + lab modules, C assembler 3 + productivity 3, "
          f"D + beacons and electric furnaces).")
    for key, need in LEVEL_NEEDS.items():
        miss = [t for t in need if not g.researched(t)]
        print(f"  level {key}: " + ("researched" if not miss else "needs " + ", ".join(miss)))
    print("   x lvl     SPM  iron ore copper ore    coal   stone crude/s furnaces assemblers  labs      MW  drills (no bonus / +mining)"
          " beacons trains roboports")
    for r in rows:
        raw = r["raw"]
        coal = raw.get("coal", 0) + r["fuel_coal"]
        print(f"{r['factor']:4} {r['level']:>3} {r['spm']:7.0f} {raw.get('iron-ore', 0):9,.0f} {raw.get('copper-ore', 0):10,.0f} "
              f"{coal:7,.0f} {raw.get('stone', 0):7,.0f} {r['crude_s']:7.0f} {r['furnaces']:8,} {r['assemblers']:10,} {r['labs']:5,} "
              f"{r['mw']:7,.0f}  {r['drills_no_bonus']:7,.0f} / {r['drills']:7,.0f} (+{r['mining_bonus'] * 100:.0f}%) "
              f"{r['beacons']:7,} {r['trains']:6} {r['roboports']:9,}")
    print("assemblers per pack (level A): " + "; ".join(
        f"{r['factor']}x " + ", ".join(f"{k} {v}" for k, v in r["per_pack"].items()) for r in rows if r["level"] == "A"))
    print("coal = recipes + furnace fuel (boiler coal for the MW column is extra: "
          + ", ".join(f"{r['factor']}x {r['boiler_coal']:,.0f}/min" for r in rows if r["level"] == "A") + " at level A).")
    print("trains and roboports rest on config/expand.json assumptions (train, cell), not on the game.")


def state(g=None, cfg=None):
    """Everything `status` prints, as data (files and world.db only)."""
    g, cfg = g or Game(), cfg or config()
    f, ticks = flows()
    db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    d = {"flows": f}
    # 1 UPS
    d["ups"] = (ticks[3] - ticks[1]) / (ticks[2] - ticks[0]) if ticks and ticks[2] and ticks[2] > ticks[0] else None
    try:
        d["entities"] = db.execute("select count(*) from entity where force = 'player'").fetchone()[0]
        d["workers"] = db.execute("select count(*) from entity where type = 'character'").fetchone()[0]
    except sqlite3.OperationalError:
        d["entities"] = d["workers"] = None
    # 2 ore
    ps = patches(db)
    d["ore"] = {}
    for ore in ORES:
        mine_ = [p for p in ps if p["name"] == ore]
        d["ore"][ore] = {"amount": sum(p["amount"] for p in mine_), "max_per_min": sum(p["per_min"] or 0 for p in mine_),
                         "patches": len(mine_), "made": f.get(f"made:{ore}", 0)}
    # 3 power
    d["power"] = {"used_mw": f.get("power:used_kw", 0) / 1000, "capacity_mw": f.get("power:capacity_kw", 0) / 1000}
    # queued x- plans
    d["units"] = {}
    for q in sorted(layout.PLANS.glob("x-*.json")):
        x = json.loads(q.read_text(encoding="utf-8")).get("x")
        if x:
            d["units"][q.stem] = x
    try:
        d["charted"] = db.execute("select count(*) from charted").fetchone()[0]
    except sqlite3.OperationalError:
        d["charted"] = 0
    d["research"] = {t: g.researched(t) for t in ("advanced-material-processing", "advanced-material-processing-2",
                                                  "solar-energy", "railway", "mining-productivity-1", "construction-robotics",
                                                  "nuclear-power", "productivity-module", "effect-transmission")}
    return d


def print_status():
    g, cfg = Game(), config()
    t0 = time.time()
    d = state(g, cfg)
    f = d["flows"]
    rows, iron_now, spm_now = targets(g, cfg)
    a = {r["factor"]: r for r in rows if r["level"] == "A"}
    lv = levels(g, cfg, d, rows)
    ups = d["ups"]
    print("constraints, in rank order (BINDING = it decides what `next` places)")
    for l in lv:
        print(f"{l['n']} {l['name']:16} {'BINDING ' if l['binding'] else ''}{l['text']}")
    print("ore charted (constraint 2)")
    for ore in ORES:
        o = d["ore"][ore]
        need = {k: a[k]["raw"].get(ore, 0) + (a[k]["fuel_coal"] if ore == "coal" else 0) for k in a}
        print(f"    {ore:10} {o['amount']:10,} in {o['patches']} patches; mined now {o['made']:5.0f}/min; every charted patch drilled "
              f"{o['max_per_min']:5,.0f}/min; need 10x {need[10]:7,.0f} / 100x {need[100]:8,.0f}/min -> lasts "
              f"{o['amount'] / max(1, need[10]) / 60:5.1f} h at 10x, {o['amount'] / max(1, need[100]):5.0f} min at 100x; "
              f"100x needs x{need[100] / max(1, o['max_per_min']):.0f} the charted sites")
    pw = d["power"]
    drill_mw = g.watts("electric-mining-drill") / 1e6
    ch = d.get("charted") or 0
    if ch:
        swath = cfg["scout"]["chart_radius"] * 2 / 32
        tiles = ch / swath * 32
        walks = math.ceil(tiles / cfg["scout"]["walk_tiles"])
        print(f"    charted {ch} chunks. Doubling the charted ore (same ore per chunk assumed; further out it is richer) = {ch} new chunks = "
              f"{tiles:,.0f} tiles walked by scouts charting {cfg['scout']['chart_radius']} tiles around themselves = {walks} walks of "
              f"{cfg['scout']['walk_tiles']} tiles ({tiles / cfg['scout']['tiles_per_s'] / 60:.0f} worker-minutes), or "
              f"{math.ceil(ch / (cfg['radar']['sector'] ** 2 * 0.55))} edge radars (x-radar-NN, about 110 new chunks each, 33 s a chunk).")
    print(f"power (constraint 3): a mine strip of 30 drills draws {30 * drill_mw:.1f} MW; 100x drills alone "
          f"{a[100]['drills_no_bonus'] * drill_mw:,.0f} MW, the whole 100x level-A factory {a[100]['mw']:,.0f} MW. "
          f"Stone and steel columns draw only their inserters; 24 electric furnaces {24 * g.watts('electric-furnace') / 1e6:.1f} MW.")
    print()
    print("supply / demand a minute (5 min average), queued expansion units, distance to 10x and 100x (level A)")
    queued = {}
    for name, x in d["units"].items():
        for i, n in (x.get("gives") or {}).items():
            queued[i] = queued.get(i, 0) + n
    tgt = {"iron-plate": "iron-ore", "copper-plate": "copper-ore", "coal": "coal", "stone": "stone"}
    for item, ore in tgt.items():
        made, used = f.get(f"made:{item}", 0), f.get(f"used:{item}", 0)
        q = queued.get(item, 0)
        t10 = a[10]["raw"].get(ore, 0) + (a[10]["fuel_coal"] if ore == "coal" else 0)
        t100 = a[100]["raw"].get(ore, 0) + (a[100]["fuel_coal"] if ore == "coal" else 0)
        print(f"  {item:13} made {made:6.0f}  used {used:6.0f}  headroom {made - used:+7.0f}  + x-plans {q:5.0f} = {made + q:6.0f}"
              f"   10x {t10:8,.0f} ({(made + q) / max(1, t10) * 100:4.0f}%)   100x {t100:9,.0f} ({(made + q) / max(1, t100) * 100:5.1f}%)")
    print(f"  {'science':13} made {spm_now:6.0f}   10x {a[10]['spm']:,.0f} SPM of all seven packs is what 10x iron feeds at level A; 100x {a[100]['spm']:,.0f}")
    print(f"  {'power MW':13} have {pw['capacity_mw']:6.1f}  used {pw['used_mw']:6.1f}   10x {a[10]['mw']:,.0f}   100x {a[100]['mw']:,.0f}")
    sh = shortage()
    worst = max(sh, key=sh.get)
    print(f"\nbinding today: " + ("server UPS; then " if ups and ups < 57 else "")
          + f"{worst} (rows and builders use {sh[worst]:.2f}x what is made). For 10x and beyond: ore charted (iron).")
    for name, x in d["units"].items():
        if x.get("gives"):
            print("  queued: " + report(name, x))
    print(f"({time.time() - t0:.1f} s)")


def islands(entities):
    """Pole centres of a plan that are wired (pole to pole, 7.5 tiles) to a pole whose supply
    area touches one of the plan's own solar panels: an island that powers itself."""
    poles = [(e["x"], e["y"]) for e in entities if e["item"] == "small-electric-pole"]
    panels = [(e["x"], e["y"]) for e in entities if e["item"] == "solar-panel"]
    live = [q for q in poles if any(abs(q[0] - s[0]) < 4 and abs(q[1] - s[1]) < 4 for s in panels)]
    seen, todo = set(live), list(live)
    while todo:
        a = todo.pop()
        for b in poles:
            if b not in seen and math.dist(a, b) <= 7.5:
                seen.add(b)
                todo.append(b)
    return seen


def check(names, verbose=True):
    """agent.oil.check, minus "not wired to the powered network" for poles of a self-powered
    island (oil.check knows only the main grid's poles as power)."""
    from . import oil
    left = []
    for name in names:
        ents = json.loads((layout.PLANS / f"{name}.json").read_text(encoding="utf-8"))["entities"]
        own = islands(ents)
        probs = oil.check([name], verbose=False)
        keep = [q for q in probs if not ("not wired to the powered network" in q
                                         and any(f"({x}, {y})" in q for x, y in own))]
        if verbose:
            print(f"check {name}: {len(ents)} entities, " + (f"{len(keep)} problems" if keep else "ok")
                  + (f" ({len(probs) - len(keep)} poles on its own solar island)" if len(probs) != len(keep) else ""))
            for q in keep:
                print("  " + q)
        left += keep
    return left


# ---------------------------------------------------------------- the plant: a whole patch, drilled and smelted

# config/expand.json "plant" overrides these
PLANT = {"min_ore": 4, "furnace": "steel-furnace", "depot_share": 0.25, "bar": 16}
# min_ore: ore tiles under a drill's 5x5 area for it to count (a sixth of the area: geometry, not scale);
# depot_share: the share of the plant's plates its builders' depot row can take (chests = that / a fast inserter);
# the hub (which way the bands flow) is the factory's centre (agent/extent.py); grid_reach from SCALED.
# A lane's furnaces fill one side of a fast plate belt (450/min): 12 steel furnaces, unless
# lane_furnaces says otherwise.

# The best tier of each piece a plant lays new (modernize): no weak pieces once the tech is there.
MODERN = {"transport-belt": ("fast-transport-belt", "logistics-2"), "underground-belt": ("fast-underground-belt", "logistics-2"),
          "splitter": ("fast-splitter", "logistics-2"), "inserter": ("fast-inserter", "fast-inserter"),
          "small-electric-pole": ("medium-electric-pole", "electric-energy-distribution-1")}


def modernize(p, g):
    """Every piece of the plan on its best researched tier (fast belts, fast inserters, medium
    poles), except on tiles another plan holds (a shared grid pole, a belt end of another
    plan): those stay as that plan has them. Returns {old: count}."""
    from collections import Counter
    done = Counter()
    for e in p.entities:
        to = MODERN.get(e["item"])
        if not to or not g.researched(to[1]):
            continue
        if any(c in p.reserved for c in p.footprint(e)):
            continue
        done[e["item"]] += 1
        e["item"] = to[0]
    return dict(done)

FAST = {"transport-belt": "fast-transport-belt", "underground-belt": "fast-underground-belt", "splitter": "fast-splitter"}


def retier(p, n0, belt):
    """Plan.route lays yellow belts: what was added since entity n0 becomes `belt`'s tier."""
    if belt == "fast-transport-belt":
        for e in p.entities[n0:]:
            e["item"] = FAST.get(e["item"], e["item"])


def ore_tiles(p, patch):
    """Tiles of the patch world.db knows (the atlas may know a patch the scanner has not seen)."""
    ore = patch["name"]
    return {t for t, v in p.world.ore.items()
            if v[0] == ore and patch["x1"] - 1 <= t[0] <= patch["x2"] + 1 and patch["y1"] - 1 <= t[1] <= patch["y2"] + 1}


def packing(tiles, min_ore=1):
    """The geometric ceiling: electric drills (3x3, mining 5x5) shoulder to shoulder on both
    sides of a belt every seventh row, no poles and no room to walk; the best of the 21
    offsets. A drill counts when at least `min_ore` ore tiles lie in its mining area."""
    if not tiles:
        return 0
    xs, ys = [t[0] for t in tiles], [t[1] for t in tiles]
    best = 0
    for rp in range(7):
        for cp in range(3):
            n = 0
            for by in range(min(ys) - 6 + rp, max(ys) + 7, 7):
                for x in range(min(xs) - 5 + cp, max(xs) + 4, 3):
                    for y in (by - 3, by + 1):
                        if sum((x + i, y + j) in tiles for i in range(-1, 4) for j in range(-1, 4)) >= min_ore:
                            n += 1
            best = max(best, n)
    return best


def numbers(g, patch, tiles=None, drills=None, furnace="stone-furnace"):
    """The table row of a patch: drills, ore, belts, furnaces, power, coal. `drills` is what a
    plan really lays; without it the walkable density (14 ore tiles a drill) is assumed."""
    ore = patch["name"]
    product = PLATE.get(ore, ore)
    n_tiles = len(tiles) if tiles else patch.get("tiles") or 0
    theory = packing(tiles) if tiles else round(n_tiles / 10.5)
    walk = drills if drills is not None else round(n_tiles / 14)
    per = g.drill(ore)
    rate = walk * per
    out = {"id": patch["id"], "ore": ore, "centre": [round(patch["cx"]), round(patch["cy"])], "amount": patch["amount"],
           "tiles": n_tiles, "scanned": bool(tiles), "drills_packed": theory, "drills": walk, "ore_per_min": round(rate),
           "ore_packed": round(theory * per), "hours": round(patch["amount"] / max(1, rate) / 60, 1),
           "belts_fast": math.ceil(rate / g.belt("fast-transport-belt")), "belts_yellow": math.ceil(rate / g.belt("transport-belt")),
           "nest_dist": round(patch.get("nest_dist") or 9999), "dist": round(patch.get("dist") or 0)}
    if product in g.recipes and ore in PLATE:
        out["stone"] = math.ceil(rate / g.ore_per(product) / g.furnace("stone-furnace", product))
        out["steel"] = math.ceil(rate / g.ore_per(product) / g.furnace("steel-furnace", product))
        n = out["stone"] if furnace == "stone-furnace" else out["steel"]
        out["coal"] = round(n * g.coal(furnace))
        ins = 3 * n * g.watts("inserter") * 0.35
    else:
        out["stone"] = out["steel"] = out["coal"] = 0
        ins = 0
    out["mw"] = round((walk * g.watts("electric-mining-drill") + ins) / 1e6, 2)
    out["plates"] = round(rate / (g.ore_per(product) if product in g.recipes and ore in PLATE else 1))
    return out


def table(ores=("iron-ore",), cfg=None):
    """Every charted patch of the ores, nearest first: [numbers]."""
    g, cfg = Game(), cfg or config()
    p = Plan("x-probe", "")
    rows = []
    for patch in sorted((r for r in patches() if r["name"] in ores), key=lambda r: r["dist"] or 0):
        patch["tiles"] = _tiles(patch)
        rows.append(numbers(g, patch, ore_tiles(p, patch) or None))
    return rows


def _tiles(patch):
    try:
        db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        return db.execute("select tiles from patch where id = ?", (patch["id"],)).fetchone()[0]
    except (sqlite3.Error, TypeError):
        return 0


def print_table(ores):
    g = Game()
    rows = table(ores)
    print(f"mining productivity +{g.mining_bonus * 100:.0f}% (research); one electric drill = {g.drill('iron-ore'):.1f} ore/min; "
          f"fast belt {g.belt('fast-transport-belt'):.0f}/min, yellow {g.belt('transport-belt'):.0f}/min; "
          f"stone furnace {g.furnace('stone-furnace'):.2f} plates/min and {g.coal('stone-furnace'):.2f} coal/min, steel furnace twice the plates on the same coal")
    print(" id ore          centre         dist  nest      amount tiles  drills: packed / walkable  ore/min  hours  fast belts  furnaces: stone / steel"
          "  coal/min stone(steel)    MW")
    tot = {}
    for r in rows:
        print(f"{r['id']:3} {r['ore']:10} ({r['centre'][0]:6},{r['centre'][1]:6}) {r['dist']:5} {r['nest_dist']:5} {r['amount']:11,} {r['tiles']:5}"
              f"{'' if r['scanned'] else '*'}     {r['drills_packed']:4} / {r['drills']:4}           {r['ore_per_min']:6,} {r['hours']:6.1f}  {r['belts_fast']:6}"
              f"              {r['stone']:4} / {r['steel']:4}        {r['coal']:5} ({r['coal'] // 2:4})      {r['mw']:6.2f}")
        t = tot.setdefault(r["ore"], {k: 0 for k in ("drills_packed", "drills", "ore_per_min", "belts_fast", "stone", "steel", "coal", "mw", "amount")})
        for k in t:
            t[k] += r[k]
    for ore, t in tot.items():
        print(f"total {ore}: {t['amount']:,} ore; drills {t['drills_packed']} packed / {t['drills']} walkable; {t['ore_per_min']:,} ore/min = "
              f"{t['belts_fast']} fast belts; furnaces {t['stone']} stone or {t['steel']} steel; coal {t['coal']}/min (steel {t['coal'] // 2}); {t['mw']:.1f} MW")
    print("packed = drills shoulder to shoulder, a belt every 7th row (10.5 tiles a drill): nothing can walk there. walkable = two free columns "
          "after every two drills (14 tiles a drill): what the builders can place (stand 1 tile clear of everything, reach 7.5). "
          "* = ore tiles not scanned into world.db yet (tiles from the atlas, drills by density).")


def field(p, g, patch, flow, pc, row=None, skip=()):
    """Drills over the whole patch as densely as a walking builder can place them: bands seven
    rows apart (drills, belt, drills: no free row between bands), in each band two drills side
    by side and then free columns (the builders' walkway, pc walkway = 3, with the poles). Every band's
    belt flows `flow` and ends just outside the field. Offsets are tried and the one with the
    most drills is laid. `row` fixes the belt rows (mod 7) to a band that stands; `skip` are
    belt rows of bands that stay as they are. Returns the bands."""
    ore = patch["name"]
    x1, y1, x2, y2 = patch["x1"], patch["y1"], patch["x2"], patch["y2"]
    at = lambda x, y: p.world.ore.get((x, y), ("",))[0]
    min_ore = pc["min_ore"]
    # walkway columns between drill pairs: a builder stands with a tile free all round
    # (tidy.CLEAR), so a walkway is three columns wide, or the middle of a field is out of reach
    ww = pc.get("walkway", 3)
    unit = 6 + ww

    def sites(cp, rp):
        bands = []
        for by in range(y1 - 6 + (rp - (y1 - 6)) % 7, y2 + 7, 7):
            if any(abs(by - k) < 7 for k in skip):
                continue
            ds = []
            for u0 in range(x1 - 12 + (cp - (x1 - 12)) % unit, x2 + 4, unit):
                for dx in (ww, ww + 3):
                    for dy, facing in ((-3, "south"), (1, "north")):
                        x, y = u0 + dx, by + dy
                        area = [at(x + i, y + j) for i in range(-1, 4) for j in range(-1, 4)]
                        if area.count(ore) >= min_ore and not any(a and a != ore for a in area) and \
                                all(p._can(x + i, y + j) for i in range(3) for j in range(3)) and p._can(x + 1, by):
                            ds.append((x, y, facing, u0))
            if ds:
                # the belt must run free from the furthest drill to the exit: drop what lies behind a block
                lo, hi = min(d[0] for d in ds), max(d[0] for d in ds) + 2
                bad = [x for x in range(lo - 1, hi + 2) if not p._can(x, by)]
                if bad and flow == "west":
                    ds = [d for d in ds if d[0] + 2 < min(bad)]
                elif bad:
                    ds = [d for d in ds if d[0] > max(bad)]
            if len(ds) >= pc.get("min_band", 4):     # a band of fewer drills is not worth its own lane
                bands.append({"y": by, "sites": ds})
        return bands

    best = None
    for rp in ([row % 7] if row is not None else range(7)):
        for cp in range(unit):
            b = sites(cp, rp)
            n = sum(len(x["sites"]) for x in b)
            if best is None or n > best[0]:
                best = (n, b)
    bands = best[1]
    per, yellow = g.drill(ore), g.belt("transport-belt")
    for b in bands:
        ds = b["sites"]
        for x, y, facing, _ in ds:
            p.add("electric-mining-drill", x, y, dir=facing)
        lo, hi = min(d[0] for d in ds), max(d[0] for d in ds) + 2
        side = max(sum(1 for d in ds if d[2] == f) for f in ("south", "north")) * per
        b["belt"] = "transport-belt" if side <= yellow / 2 else "fast-transport-belt"
        a, z = ((hi, b["y"]), (lo - 1, b["y"])) if flow == "west" else ((lo, b["y"]), (hi + 1, b["y"]))
        p.belt([a, z], item=b["belt"])
        b["end"] = z
        b["poles"] = []
        # one medium pole a walkway (wire reach 9, the next walkway is `unit` = 9 on) at its first column
        # leaves the other two free from band to band: two poles side by side close it into pockets
        medium = g.researched("electric-energy-distribution-1")
        for u0 in sorted({d[3] for d in ds} | {d[3] + unit for d in ds if d[0] == d[3] + ww + 3}):
            for k in ((0,) if medium else (0, 1)):
                if p.add("medium-electric-pole" if medium else "small-electric-pole", u0 + k, b["y"] - 1, optional=True):
                    b["poles"].append((u0 + k, b["y"] - 1))
        b["drills"] = len(ds)
        b["ore"] = min(len(ds) * per, g.belt(b["belt"]), 2 * min(side, g.belt(b["belt"]) / 2) if side * 2 > len(ds) * per else 1e9)
        del b["sites"]
    return bands


def site_free(p, box):
    ok = lambda x, y: p._can(x, y) and (x, y) not in p.world.ore and known(x, y)
    xa, ya, xb, yb = box
    return all(ok(x, y) for x in range(xa, xb, 3) for y in range(ya, yb, 3)) and \
        all(ok(x, y) for x in range(xa, xb) for y in range(ya, yb))


def plate_groups(rates, side):
    """Lanes (top to bottom) onto collector columns, consecutive lanes a column: the last lane
    of a group turns into the column (its plates on the column's downstream side); the others
    side-load, onto the upstream side while it has room, else onto the downstream side (they
    pass under the column and come back). Each side carries at most `side` a minute.
    Returns [{"lanes": [...], "turner": j, "up": [...], "down": [...]}]."""
    groups, i = [], 0
    while i < len(rates):
        best = None
        for j in range(i, len(rates)):
            if rates[j] > side:
                break
            up, down, u, d = [], [], 0, rates[j]
            ok = True
            for m in range(i, j):
                if u + rates[m] <= side:
                    up.append(m)
                    u += rates[m]
                elif d + rates[m] <= side:
                    down.append(m)
                    d += rates[m]
                else:
                    ok = False
                    break
            if not ok:
                break
            best = {"lanes": list(range(i, j + 1)), "turner": j, "up": up, "down": down}
        if best is None:
            best = {"lanes": [i], "turner": i, "up": [], "down": []}
        groups.append(best)
        i = best["lanes"][-1] + 1
    return groups


def plant(name, g, cfg, patch, dry=False, quiet=False, over=None):
    """PLAN NAME: the whole patch as one plant, sized to the patch, nothing to the depot rule.

    Drills on every ore tile a walking builder can reach (field: bands seven rows apart, two
    drills and two free columns), each band's belt into one furnace lane, or through a splitter
    into two when the band carries more than a lane's furnaces take (lane_furnaces); every lane
    has as many furnaces as its ore needs. Coal by belt: one main down the lane heads (a
    splitter a lane) from `coal_from`, its first splitter's other side going on to `coal_out`
    (a coal consumer downstream). Plates: the first lane passes a builders' depot row (sized
    to depot_share of the plant's plates), then the lanes gather on collector columns (each
    side of a fast belt at most half the belt) and the columns merge into as few fast belts as
    carry the plates; each ends on a handover tile of `outs` (the trunk). Power from the grid.

    `over`: at [x0, y0] (the lane heads; default: free ground beside the patch toward the
    factory), flow, drop (plans that this one replaces: their ground is free), adopt (boxes
    whose standing entities are scrapped first), coal_from [x, y], coal_out [x, y, dir],
    outs [[x, y, dir], ...], pole [x, y] (the grid pole to wire to), lane_furnaces."""
    pc, over = {**PLANT, **cfg.get("plant", {})}, over or {}
    ore, product = patch["name"], PLATE[patch["name"]]
    furnace = over.get("furnace") or (pc["furnace"] if g.researched(TIER_TECH[pc["furnace"]]) else "stone-furnace")
    drop = set(over.get("drop", []))
    adopt = [tuple(b) for b in over.get("adopt", [])]
    p = Plan(name, "", reserve={q.stem for q in layout.PLANS.glob("*.json") if q.stem not in drop and q.stem != name},
             adopt=adopt, own=over.get("own", ()))
    inside = lambda t: any(b[0] <= t[0] < b[2] and b[1] <= t[1] < b[3] for b in adopt)
    # what stands in the adopted boxes is scrapped before the build: no pole there is reused,
    # except what another plan holds too (a pole robots-ring-03 shares with east-iron-1 stays,
    # and stays its tier: save() keeps a standing small pole small)
    for t in [t for t in p.world.solid if inside(t) and t not in p.reserved]:
        del p.world.solid[t]
    x1, y1, x2, y2 = patch["x1"], patch["y1"], patch["x2"], patch["y2"]
    tiles = ore_tiles(p, patch)
    if len(tiles) < 30:
        p.problems.append(f"patch {patch['id']}: its ore tiles are not in world.db (bin/world scan the box {x1},{y1} {x2},{y2})")
        return p, None
    centre = cfg.get("_centre") or [0, 0]
    flow = over.get("flow") or ("west" if patch["cx"] > centre[0] else "east")
    flip = flow == "west"
    sgn = -1 if flip else 1
    p.phase = 2
    bands = field(p, g, patch, flow, pc, over.get("row"), over.get("skip", ()))
    drills = sum(b["drills"] for b in bands)
    per = g.furnace(furnace, product)
    opp = g.ore_per(product)
    nmax = over.get("lane_furnaces") or pc.get("lane_furnaces") or max(2, int(g.belt("fast-transport-belt") / 2 / per))
    if drills < 2 * len(bands):
        p.problems.append(f"patch {patch['id']}: only {drills} free drill sites")
        return p, None
    # lanes: a band, or half a band behind a splitter
    lanes = []
    for b in bands:
        k = 2 if b["ore"] / opp / per > nmax else 1
        for j in range(k):
            lanes.append({"band": b, "part": j, "of": k, "ore": b["ore"] / k})
    counts = [math.ceil(l["ore"] / opp / per) for l in lanes]
    counts = [c + c % 2 for c in counts]
    plates_total = sum(min(c * per, l["ore"] / opp) for c, l in zip(counts, lanes))
    share = over.get("depot_share", pc["depot_share"])
    # share 0: no depot row ahead of the consumers (the builders take from depots downstream)
    n_depot = max(2, math.ceil(plates_total * share / g.inserter("fast-inserter"))) if share else 0
    width = 1 + 5 * (max(counts) // 2) + 2 + 1
    height = 10 * len(lanes) - 3
    spot = tuple(over["at"]) if over.get("at") else None
    if not spot:
        for gap in (12, 20, 30, 44, 60):
            for dy in (0, -10, 10, -20, 20, -30, 30, -45, 45):
                hx, hy = (x1 - gap if flip else x2 + gap), (y1 + y2) // 2 - height // 2 + dy
                box = (hx - width - 12, hy - 8, hx + 6, hy + height + 4) if flip else (hx - 6, hy - 8, hx + width + 12, hy + height + 4)
                if site_free(p, box):
                    spot = (hx, hy)
                    break
            if spot:
                break
    if not spot:
        p.problems.append(f"patch {patch['id']}: no free {width + 18}x{height + 12} ground beside it for {len(lanes)} furnace lanes")
        return p, None
    x0, y0 = spot
    # --- the furnace lanes, coal first (phase 0: what other units hang on is built first)
    p.phase = 1
    plate_belt = "fast-transport-belt"
    a = array(p, g, x0, y0, len(lanes), "fast-transport-belt", furnace, product, 0, 0, [0] * len(lanes),
              pc["bar"], counts=counts, flip=flip, plate_belt=plate_belt)
    p.phase = 0
    cx = x0 - 3 * sgn
    left = cx + sgn if flip else cx          # the western tile of a south-facing splitter
    for i in range(len(lanes)):
        r = y0 + 10 * i
        if i < len(lanes) - 1:
            p.add("splitter", left, r - 1, dir="south")
            p.belt([(cx + sgn, r), (x0 - sgn, r)], last=flow)
            p.belt([(cx, r), (cx, r + 8)])
        else:
            if i:
                p.add("transport-belt", cx, r - 1, dir="south")    # the column's last tile: no splitter here
            p.belt([(cx, r), (x0 - sgn, r)], last=flow)
    p.belt([(cx, y0 - 3), (cx, y0 - 2)]) if not over.get("coal_out") else None
    # --- ore: every band into its lane(s)
    p.phase = 2
    jobs = []
    for b in bands:
        mine_lanes = [k for k, l in enumerate(lanes) if l["band"] is b]
        ex, ey = b["end"]
        if len(mine_lanes) == 2:
            sx = ex + sgn
            # a splitter facing the flow just past the band's last belt; its second tile below
            ok = p.add(SPLITTER[b["belt"]], sx, ey, dir=flow)
            sources = [(sx + sgn, ey), (sx + sgn, ey + 1)]
            if not ok:
                p.problems = [q for q in p.problems if "splitter" not in q]
                p.add(SPLITTER[b["belt"]], sx, ey - 1, dir=flow)
                sources = [(sx + sgn, ey - 1), (sx + sgn, ey)]
        else:
            sources = [(ex + sgn, ey)]
            p.add(b["belt"], ex + sgn, ey, dir=flow)
            sources = [(ex + 2 * sgn, ey)]
        jobs += [(src, k, b) for src, k in zip(sources, mine_lanes)]
    p.held |= {src for src, _, _ in jobs}
    for src, k, b in jobs:
        p.held.discard(src)
        n0 = len(p.entities)
        p.route(src, tuple(a["lanes"][k]["ore_in"]), last=flow)
        retier(p, n0, b["belt"])
    for k, (l, c) in enumerate(zip(lanes, counts)):
        lane = a["lanes"][k]
        lane["ore_per_min"] = round(l["ore"])
        lane["furnaces"] = c
        lane["plates_per_min"] = round(min(c * per, l["ore"] / opp, g.belt(plate_belt) / 2))
    # the coal ends are kept free while the plates are routed
    p.held |= {tuple(over["coal_from"])} if over.get("coal_from") else set()
    p.held |= {tuple(over["coal_out"][:2])} if over.get("coal_out") else set()
    # --- plates: collector columns (one per output belt as far as the sides allow), a builders'
    # depot row on each, then on to the handover tiles
    p.phase = 1
    side = g.belt("fast-transport-belt") / 2
    rates = [l["plates_per_min"] for l in a["lanes"]]
    edge = (min if flip else max)(l["plates_next"][0] for l in a["lanes"])
    top = y0 - 2
    f = sgn
    back = "east" if flip else "west"
    ug = FAST["underground-belt"]
    groups = plate_groups(rates, side)
    heads = []
    outs = over.get("outs") or []
    if outs and len(groups) > len(outs):
        p.problems.append(f"plates: {len(groups)} collector belts but {len(outs)} handover tiles")
    per_out = math.ceil(n_depot / len(groups))
    depots = []
    # over.col_shift: the first collector column that many tiles further out (round a turret)
    xc = edge + f * over.get("col_shift", 0)
    for k, gr in enumerate(groups):
        # the next column clears this one's U-turns (two tiles downstream) and nothing more
        xc = xc + f * (1 if k == 0 else (3 if groups[k - 1]["down"] else 2))
        row = lambda m: y0 + 10 * m + 6
        j = gr["turner"]
        p.belt([(a["lanes"][j]["plates_next"][0], row(j)), (xc, row(j)), (xc, top)], item=plate_belt)
        for m in gr["up"]:
            p.belt([(a["lanes"][m]["plates_next"][0], row(m)), (xc - f, row(m))], item=plate_belt, last=flow)
        for m in gr["down"]:
            r_ = row(m)
            if a["lanes"][m]["plates_next"][0] != xc - f:
                p.belt([(a["lanes"][m]["plates_next"][0], r_), (xc - 2 * f, r_)], item=plate_belt, last=flow)
            p.add(ug, xc - f, r_, dir=flow, ug="input")
            p.add(ug, xc + f, r_, dir=flow, ug="output")
            p.add(plate_belt, xc + 2 * f, r_, dir="north")
            p.add(plate_belt, xc + 2 * f, r_ - 1, dir=back)
            p.add(plate_belt, xc + f, r_ - 1, dir=back)
        per_min = sum(rates[m] for m in gr["lanes"])
        # one side each, alternately, so that the depot rows of neighbouring columns do not meet
        dep = supply(p, g, (xc, top - 1), "north", per_out, product, pc["bar"], plate_belt,
                     sides=(("east",) if k % 2 == 0 else ("west",)) if flip else (("west",) if k % 2 == 0 else ("east",)))
        depots += dep["depots"]
        start = tuple(dep["next"])
        sides_ = [round(sum(rates[m] for m in gr["up"])), round(rates[j] + sum(rates[m] for m in gr["down"]))]
        if k < len(outs):
            hx, hy, hd = outs[k]
            heads.append({"at": [hx, hy], "dir": hd, "item": product, "per_min": per_min, "cap": round(2 * side),
                          "sides": sides_, "_from": start})
        else:
            p.add(plate_belt, *start, dir="north")
            heads.append({"at": list(start), "dir": "north", "item": product, "per_min": per_min, "cap": round(2 * side),
                          "sides": sides_, "open": True})
    p.depots = depots
    p.held |= {h["_from"] for h in heads if "_from" in h} | {tuple(h["at"]) for h in heads if "_from" in h}
    for h in heads:
        if "_from" in h:
            start = h.pop("_from")
            p.held -= {start, tuple(h["at"])}
            n0 = len(p.entities)
            p.route(start, tuple(h["at"]), last=h["dir"])
            retier(p, n0, plate_belt)
    # --- coal into the main (laid after the plates: the routes go round them)
    p.phase = 0
    p.held -= {tuple(over.get("coal_from") or ()), tuple((over.get("coal_out") or [None, None])[:2])}
    if over.get("coal_out"):
        p.add("splitter", left, y0 - 3, dir="south")
        p.belt([(cx, y0 - 2)], last="south")
        ox, oy, od = over["coal_out"]
        p.route((cx + sgn, y0 - 2), (ox, oy), last=od)
        coal_head = (cx, y0 - 4)
    else:
        coal_head = (cx, y0 - 4)
    if over.get("coal_from"):
        p.route(tuple(over["coal_from"]), coal_head, last="south")
        coal = f"belt from {tuple(over['coal_from'])}"
    else:
        coal = None
        p.problems.append(f"patch {patch['id']}: no coal belt reaches it (over.coal_from); furnaces need fuel by belt")
    # --- power: lanes, bands, the grid
    p.phase = 0
    for la, lb in zip(a["lanes"], a["lanes"][1:]):
        p.wire(tuple(la["pole"]), tuple(lb["pole"]))
    for ba, bb in zip(bands, bands[1:]):
        if ba["poles"] and bb["poles"]:
            pa = min(ba["poles"], key=lambda t: sgn * t[0])
            p.wire(pa, min(bb["poles"], key=lambda t: math.dist(t, pa)))
    mid = a["lanes"][len(a["lanes"]) // 2]["pole"]
    near = min((q for b in bands for q in b["poles"]), key=lambda t: math.dist(t, mid), default=None)
    if near:
        p.wire(tuple(mid), near)
    pole = tuple(a["lanes"][0]["pole"])
    if over.get("pole"):
        home = tuple(over["pole"])
    else:
        standing = [t for t, nme in p.world.solid.items() if nme in ("small-electric-pole", "medium-electric-pole", "big-electric-pole")
                    and not inside(t)]
        home = min(standing, key=lambda t: math.dist(t, pole), default=None)
    grid = bool(home) and math.dist(home, pole) <= pc["grid_reach"]
    if grid:
        p.wire(home, pole)
    plates = sum(rates)
    upgraded = modernize(p, g)
    for tap_ in over.get("taps") or ():
        # a splitter in one of the plant's plate belts; the plan named in "for" takes its other output
        if any(c in p.tiles for c in splitter_tiles(tuple(tap_["at"]), tap_["dir"])):
            p.entities, msgs = splice(p.entities, tuple(tap_["at"]), tap_["dir"], tap_.get("priority"), tiles=p.tiles)
            p.problems += msgs
        else:
            p.problems.append(f"tap {tap_['at']} for {tap_.get('for')}: no belt of the plant there")
    ins = sum(g.watts(e["item"]) for e in p.entities if e["item"].endswith("inserter"))
    nums = numbers(g, patch, tiles, drills, furnace)
    upg = "steel-furnace" if furnace == "stone-furnace" else None
    info = {"kind": "plant", "item": product, "patch": patch["id"], "centre": [patch["cx"], patch["cy"]], "ore_amount": patch["amount"],
            "ore_tiles": len(tiles), "drills_packed": nums["drills_packed"], "drills": drills,
            "bands": [[b["y"], b["drills"], round(b["ore"])] for b in bands],
            "ore_per_min": round(sum(b["ore"] for b in bands)), "furnace": furnace, "furnaces": sum(counts), "gives": {product: plates},
            "lanes": [{k: v for k, v in l.items() if k in ("ore_in", "coal_in", "ore_per_min", "furnaces", "plates_per_min")} for l in a["lanes"]],
            "at": [x0, y0], "flow": flow, "heads": heads, "coal_in": list(coal_head),
            "coal_per_min": round(sum(counts) * g.coal(furnace), 1), "coal": coal or "OPEN",
            "fuel_source": "belt" if coal else None,
            "power": f"grid, wired to the pole at {home}" if grid else "OPEN: no grid pole within reach",
            "mw": round((drills * g.watts("electric-mining-drill") + 0.35 * ins) / 1e6, 2),
            "mw_peak": round((drills * g.watts("electric-mining-drill") + ins) / 1e6, 2),
            "limit": "drills (every ore tile is under a drill)", "needs": list(over.get("needs", [])),
            "tech": [t for t in (BELT_TECH["fast-transport-belt"], TIER_TECH.get(furnace)) if t],
            "depot_chests": len(p.depots), "modernized": upgraded, "upgrade": upg and {"to": upg, "furnaces": sum(counts) // 2,
                                                                  "note": "steel furnaces in place: the same plates on half the coal; half of them do the work"},
            "dist": round(patch.get("dist") or 0), "nest_dist": round(patch.get("nest_dist") or 9999)}
    p.description = (f"Plant on {ore} patch {patch['id']} at ({patch['cx']:.0f},{patch['cy']:.0f}), {patch['amount']:,} ore on {len(tiles)} tiles: "
                     f"{drills} electric drills in {len(bands)} bands (shoulder to shoulder with no walkway {nums['drills_packed']}; every ore tile "
                     f"is under a drill), {info['ore_per_min']} ore/min at +{g.mining_bonus * 100:.0f}% -> {sum(counts)} {furnace} in "
                     f"{len(lanes)} lanes ({', '.join(str(c) for c in counts)}; heads at x={x0}, y={y0}..{y0 + height}) = {plates} {product}/min. "
                     f"Coal {info['coal_per_min']}/min by belt ({info['coal']})"
                     + (f", the rest on to {tuple(over['coal_out'][:2])}" if over.get("coal_out") else "")
                     + f". Plates: {len(lanes)} lanes onto {len(heads)} fast belt(s), each passing a builders' depot row ({len(p.depots)} chests), "
                     f"({', '.join(str(h['per_min']) for h in heads)}/min) to {[h['at'] for h in heads]}. Power {info['mw']} MW ({info['power']})."
                     + (f" Later: {upg} in place (bin/expand upgrade {name} {upg})." if upg else "") + " agent/expand.py")
    return p, finish(p, g, info, dry, quiet, extra={"replaces": sorted(drop & set(over.get("replaces", drop)))} if over.get("replaces") else None)


# ---------------------------------------------------------------- the east plant and its trunk

# The east iron patch (452,9): what the plant replaces, where it stands, where its plates go.
# config/expand.json "plants": {"east": {...}} overrides any key.
EAST = {
    "near": [452, 9], "ore": "iron-ore", "name": "x-east-plant", "trunk": "x-east-trunk",
    # heads at x = 425: the coal column (x = 428) clears the pole (429,3) that robots-ring-03 shares;
    # 12 steel furnaces a lane at most, so the lanes stay east of robots-ring-03's roboport (384,-2)
    "at": [425, -22], "lane_furnaces": 12,
    # no depot row at the plant: it would sit ahead of every consumer (the builders take from depots downstream)
    "depot_share": 0,
    # rocket-feed's drills (bands C, D) and its ore belt east of x = feed_cut are the plant's ground now;
    # what lies west of it (the coal for the rocket block, the ore belt to (108,-16)) stays (east_feed)
    "feed": "rocket-feed", "feed_cut": 360,
    "replaces": ["east-iron-1", "east-iron-2", "coal-2-east", "x-east-plant-a"],
    # the defence ring's turrets stay where defense.py puts them: the plant goes round them
    "drop": ["east-iron-1", "east-iron-2", "coal-2-east", "rocket-feed", "rail-east-iron"],
    "col_shift": 2,           # the collector columns pass west of defense-ring-e's turret at (403,2)
    # standing parts of east-iron-1 that are scrapped before the plant is built (x1, y1, x2, y2; ends exclusive)
    "adopt": [[364, -25, 432, -6], [429, -16, 476, 31], [369, -28, 370, -24], [362, -25, 364, -6]],
    "coal_from": [369, -28], "coal_out": [370, -14, "west"],
    # belt A onto the old plate row of the trunk, belt B north of the trunk to the mall and v2 inlets
    "outs": [[364, -27, "west"], [367, -31, "west"]], "pole": [366, -29],
    "rows": {"poles": -29, "coal": -28, "a": -27, "steel": -26}, "x_east": 363,
    # belt A: priority to the science lane (sideload beside its head), the rest on to bus lane 59
    # and the x-east-link depot chests. Belt B: the v2 gate, priority to the mall-1 inlet further on.
    "science": [9, -25, "west"], "science_split_y": [-32, -70],
    # x-east-link: a splitter on belt A's last row (y = -152, going west) with priority to lane 59 (its
    # south output); the north output is the builders' depot: it fills only from what lane 59 does not take
    "link": {"split": [91, -153], "chests": 4, "bar": 16, "name": "x-east-link"},
    "b": {"from": [366, -31], "split_x": 223, "split_y": -32, "v2": [222, -36, "north"], "mall": [150, -36, "north"]},
    # belt A's overflow to v2-cell-1a (2026-12-20): belt A stood backed up (28 of its 30 furnaces output-blocked)
    # while the cell's iron gates got a third of their need. A splitter in belt A's column (x = 400) above its
    # last row join, priority to the old route (right output, on north to the trunk); the left output is
    # v2-feed-iron-3's (agent/cellfeed.py), it gets what the old route does not take
    "taps": [{"at": [399, -22], "dir": "north", "priority": "right", "for": "v2-feed-iron-3"}],
}


def east_cfg(cfg):
    return {**EAST, **((cfg.get("plants") or {}).get("east") or {})}


def east_plant(g, cfg, dry=False, quiet=False):
    e = east_cfg(cfg)
    ore = e["ore"]
    patch = min((r for r in patches() if r["name"] == ore), key=lambda r: math.dist((r["cx"], r["cy"]), e["near"]))
    over = {k: e[k] for k in ("at", "drop", "adopt", "coal_from", "coal_out", "outs", "pole", "replaces",
                              "lane_furnaces", "row", "skip", "flow", "depot_share", "col_shift", "taps") if k in e}
    over["needs"] = [e["trunk"]]
    over["drop"] = list(over["drop"]) + [e["name"] + "-a"]     # its own stage A (east_stage) is not in its way
    over["own"] = [e["name"] + "-a"]                            # ...and what stands of it is the plant's own
    return plant(e["name"], g, cfg, patch, dry=dry, quiet=quiet, over=over)


def east_feed(g, cfg, dry=False, quiet=False):
    """plans/rocket-feed.json without what the east plant replaces: its drills on the patch and
    its ore belt east of x = feed_cut (all on the plant's ground). Kept: the coal for the rocket
    block's plastic and the ore belt west of the cut down to the rocket block's inlet (108,-16):
    a stub that the plant can feed again (or rocket-smelt can be fed plates instead)."""
    e = east_cfg(cfg)
    name, cut = e["feed"], e["feed_cut"]
    q = layout.PLANS / f"{name}.json"
    p = Plan(name, "")
    if not q.exists():
        p.problems.append(f"{name}: no plan file")
        return p, None
    d = json.loads(q.read_text(encoding="utf-8"))
    keep = [x for x in d["entities"] if math.floor(x["x"]) < cut]
    gone = len(d["entities"]) - len(keep)
    p.entities = keep
    note = (f" East of x = {cut} it was replaced by the east plant (agent/expand.py east_feed: its drills and "
            f"its ore belt there); the ore belt west of x = {cut} is a stub until something feeds it again.")
    desc = d.get("description", "").split(" East of x = ")[0]
    p.description = desc + (note if gone or " East of x = " in d.get("description", "") else "")
    if not gone:
        dry = True       # nothing to take out: the file stays as it is
    info = {"kind": "trim", "kept": len(keep), "removed": gone, "cut": cut}
    if dry:
        if not quiet:
            print(f"(dry) {name}: {len(keep)} kept, {gone} removed (east of x = {cut})")
        return p, info
    d["entities"], d["description"] = keep, p.description
    write_atomic(q, json.dumps(d, indent=1, ensure_ascii=False))
    if not quiet:
        print(f"{name}: {len(keep)} kept, {gone} removed (east of x = {cut})")
    return p, info


def east_link(g, cfg, dry=False, quiet=False):
    """plans/x-east-link.json: the builders' depot of the east trunk, filled from overflow only.
    x-east-trunk puts a splitter in belt A's last row before lane 59 (west-facing, priority to
    its south output: on to lane 59 and the robot fab). Its north output runs west on the row
    above to the chests: fast inserters, one chest each. While lane 59 takes everything the
    splitter sends nothing north; when lane 59 backs up, the overflow fills the chests.
    Without splitter priority in the game the split is half and half: queue this plan only
    when priority works (until then the north output has no belt and everything goes south)."""
    e = east_cfg(cfg)
    lk = e["link"]
    name = lk["name"]
    p = Plan(name, "")
    lx, ly = lk["split"]
    n = lk["chests"]
    # north output of the splitter: tile (lx - 1, ly); the depot belt west from there
    xs = list(range(lx - 1, lx - 1 - n, -1))
    p.belt([(xs[0], ly), (xs[-1], ly)], item="fast-transport-belt")
    depots = []
    for x in xs:
        p.add("fast-inserter", x, ly - 1, drop="north")
        p.add("iron-chest", x, ly - 2, bar=lk["bar"])
        depots.append({"item": "iron-plate", "chest": [x + 0.5, ly - 2 + 0.5], "stand": [x + 0.5, ly - 3 + 0.5]})
    # a pole at each end of the inserter row (a small pole supplies 2.5 tiles each way)
    pole = (xs[-1] - 1, ly - 1)
    p.add("small-electric-pole", *pole)       # save() names it by the best researched tier
    p.add("small-electric-pole", lx, ly - 1)
    standing = [q for q, nme in p.world.solid.items() if nme in ("small-electric-pole", "medium-electric-pole")
                and q not in p.ignore and math.dist(q, pole) <= 40]
    home = min(standing, key=lambda q: math.dist(q, pole), default=None)
    if home:
        p.wire(home, pole)
    else:
        p.problems.append(f"{name}: no standing pole within 40 tiles of {pole}")
    p.depots = depots
    info = {"kind": "tap", "item": "iron-plate", "at": [lx, ly], "chests": n, "bar": lk["bar"], "overflow": True,
            "pole_from": list(home) if home else None, "needs": [e["trunk"]],
            "depot_intake": round(n * g.inserter("fast-inserter"))}
    p.description = (f"Builders' depot of the east trunk, filled from overflow only: x-east-trunk's splitter at ({lx},{ly}..{ly + 1}) "
                     f"sends belt A on to lane 59 first (priority south); its north output runs west along y = {ly} to {n} fast "
                     f"inserters and iron chests ({lk['bar']} stacks each). Queue it when splitter priority works in the game. agent/expand.py")
    return p, finish(p, g, info, dry, quiet)


def east_stage(g, cfg, dry=False, quiet=False, plant_plan=None):
    """plans/x-east-plant-a.json: the part of plans/x-east-plant.json that can be built while the
    old east rows still stand and work (from world.db: every piece whose tiles are free, or
    hold a lower tier of it that the builder upgrades in place). Built first, it leaves the
    switch-over (scrap the old rows, build the rest of x-east-plant) as short as it can be.
    Regenerate it after `bin/world scan` of the area; once x-east-plant stands it is retired."""
    e = east_cfg(cfg)
    src = layout.PLANS / f"{e['name']}.json"
    name = e["name"] + "-a"
    p = Plan(name, "")
    if plant_plan is not None:
        plant_plan.apply_tiers()      # the tiers save() would give it
        d = {"entities": plant_plan.entities}
    elif src.exists():
        d = json.loads(src.read_text(encoding="utf-8"))
    else:
        p.problems.append(f"{name}: no {src.name}")
        return p, None
    xs, ys = [q["x"] for q in d["entities"]], [q["y"] for q in d["entities"]]
    names = {0: "north", 4: "east", 8: "south", 12: "west"}
    at = {}           # (x, y) -> (name, dir) of what stands centred there
    for nm, x, y, k in p.world.db.execute("select name, x, y, dir from entity where x between ? and ? and y between ? and ?",
                                          (min(xs) - 2, max(xs) + 2, min(ys) - 2, max(ys) + 2)):
        at[(x, y)] = (nm, names.get(k, "north"))
    keep, held = [], Counter()
    for ent in d["entities"]:
        st = [p.world.solid.get(c) for c in p.footprint(ent)]
        free = not any(st)
        # a lower tier the builder upgrades in place, turned the same way (a belt of the old rows
        # that the plant runs the other way waits: turning it would stop the old rows now)
        here = at.get((ent["x"], ent["y"]))
        lower = (len(set(st)) == 1 and here is not None and here[0] == st[0] and layout.same_family(st[0], ent["item"])
                 and (st[0] == ent["item"] or layout.base(ent["item"]) not in layout.NO_UPGRADE)
                 and ("dir" not in ent or here[1] == ent["dir"]) and "drop" not in ent)
        shared = any(c in p.reserved for c in p.footprint(ent))   # another plan's piece: it stands already
        if (free or lower) and not shared:
            keep.append(ent)
        else:
            held[ent["item"]] += 1
    # what a builder cannot reach while the old rows stand waits too
    from . import tidy
    walk = tidy.Walk(plans=[], extra=keep)
    stuck = [q for q in keep if walk.stand_for(q["x"], q["y"]) is None]
    for q in stuck:
        held[q["item"]] += 1
    keep = [q for q in keep if q not in stuck]
    # an inserter waits with the machine or belt it serves (it would only face the old rows)
    full = {c for q in d["entities"] for c in p.footprint(q)}
    have = {c for q in keep for c in p.footprint(q)}
    reach = {"long-handed-inserter": 2}
    late = []
    for q in keep:
        if "inserter" not in q["item"] or "drop" not in q:
            continue
        dx, dy = STEP[q["drop"]]
        x, y, r = math.floor(q["x"]), math.floor(q["y"]), reach.get(q["item"], 1)
        ends = [(x + dx * r, y + dy * r), (x - dx * r, y - dy * r)]
        if any(t in full and t not in have for t in ends):
            late.append(q)
    for q in late:
        held[q["item"]] += 1
    keep = [q for q in keep if q not in late]
    p.entities = keep
    p.tiers = False          # x-east-plant chose the tiers already
    info = {"kind": "stage", "of": e["name"], "entities": len(keep), "left": sum(held.values()), "left_by": dict(held),
            "needs": [e["trunk"]]}
    p.description = (f"Stage A of {e['name']}: the {len(keep)} of its {len(d['entities'])} pieces that can be built while "
                     f"east-iron-1/-2 and coal-2-east still stand ({sum(held.values())} wait for their ground). agent/expand.py east_stage")
    c = cost(g, keep)
    info.update(c)
    if not dry:
        meta = {"x": info}
        write_atomic(layout.PLANS / f"{name}.json", json.dumps({"name": name, "description": p.description, **meta,
                                                                  "entities": keep}, indent=1, ensure_ascii=False))
    if not quiet:
        print(("(dry) " if dry else "") + f"{name}: {len(keep)} entities, iron {c['iron']:,}, copper {c['copper']:,}; "
              f"{sum(held.values())} left for the switch-over ({', '.join(f'{n} {k}' for k, n in held.most_common(5))})")
    return p, info


def east_trunk(g, cfg, dry=False, quiet=False):
    """plans/x-east-trunk.json: the trunk from the east plant to its consumers. It takes over
    everything of east-iron-1 west of the old furnace block (so that east-iron-1 can be
    retired): the coal takers at coal-1 (now fast inserters), the coal belt east to the plant,
    the steel row to bus lane 41 (steel-3 puts its steel on it), the pole line; and the plate
    path: belt A along the old plate row and north along x = 94 to the head of bus lane 59
    (past x-east-link's depot chests), now fast belt. On x = 94 a splitter with priority to
    the science lane: its branch goes to the side of lane 8 just above its head. Belt B (the
    plant's second output) runs north of the trunk west to the v2 gate (222,-37), a splitter
    there with priority to the belt going on to the mall-1 inlet (150,-37)."""
    e = east_cfg(cfg)
    name = e["trunk"]
    rows = e["rows"]
    drop = set(e["drop"])
    xa = e["x_east"]
    p = Plan(name, "", reserve={q.stem for q in layout.PLANS.glob("*.json") if q.stem not in drop and q.stem != name},
             adopt=[(40, -160, xa + 6, rows["steel"] + 1)])
    src = layout.PLANS / "east-iron-1.json"
    if not src.exists():
        src = layout.PLANS / f"{name}.json"
    old = json.loads(src.read_text(encoding="utf-8"))["entities"] if src.exists() else []
    if not old:
        p.problems.append("east trunk: neither east-iron-1 nor an earlier x-east-trunk to take the trunk over from")
        return p, None
    tile = lambda ent: (math.floor(ent["x"]), math.floor(ent["y"]))
    fast = "fast-transport-belt"
    # where belt A meets the science branch: a north-facing splitter on x = 94
    col = {tile(ent)[1] for ent in old if tile(ent)[0] == 94 and ent["item"] == "transport-belt" and ent.get("dir") == "north"}
    split_y = None
    for y in range(e["science_split_y"][0], e["science_split_y"][1], -1):
        if y in col and y - 1 in col and p._can(93, y) and p._can(93, y - 1):
            split_y = y
            break
    if split_y is None:
        p.problems.append("east trunk: no room for the science splitter beside x = 94")
        return p, None
    # 1. what is taken over (west of the old furnace block), plate path as fast belt
    p.phase = 0
    kept = 0
    lx, ly = e["link"]["split"]
    link_tiles = {(lx, ly), (lx, ly + 1)}
    for ent in old:
        x, y = tile(ent)
        item = ent["item"]
        if x > xa + 5 or (x > xa and item != "small-electric-pole" and not (y == rows["coal"] and item.endswith("belt"))):
            continue
        if item == "small-electric-pole" and y > rows["steel"] and x > 97:
            continue
        if (x, y) in ((94, split_y), (94, split_y - 1)):
            continue
        if (x, y) in link_tiles:
            continue
        if item.endswith("belt") and x > 97 and (y > rows["steel"] or (x == xa and y == rows["steel"])):
            continue        # the old furnace block's columns into the trunk rows: scrapped
        plate = item.endswith("belt") and ((y == rows["a"] and x >= 94) or (x == 94 and y <= rows["a"] and ent.get("dir") == "north")
                                           or y == -152)
        extra = {k: v for k, v in ent.items() if k in ("dir", "ug", "drop")}
        if item == "inserter" and x == 56:
            p.add("fast-inserter", x, y, replace=True, **extra)
        elif plate:
            p.add(FAST.get(item, item), x, y, replace=True, **extra)
        else:
            p.add(item, x, y, replace=True, **extra)
        kept += 1
    # the overflow splitter of x-east-link: west-facing, left = south = on to lane 59
    p.add(FAST["splitter"], lx, ly, dir="west", priority="left", replace=True)
    # 2. belt A: priority to the science lane
    p.add(FAST["splitter"], 93, split_y, dir="north", priority="left", replace=True)
    p.add(fast, 94, split_y - 1, dir="north", replace=True)
    sx, sy, sd = e["science"]
    n0 = len(p.entities)
    p.route((93, split_y - 1), (sx, sy), last=sd)
    retier(p, n0, fast)
    science = {"split": [93, split_y], "into": [sx, sy], "pieces": len(p.entities) - n0}
    # 3. belt B: from the plant's handover west, the v2 gate, then the mall-1 inlet
    b = e["b"]
    bx, by_ = b["split_x"], b["split_y"]
    n0 = len(p.entities)
    p.route(tuple(b["from"]), (bx + 1, by_ + 1), last="west")
    retier(p, n0, fast)
    long_b = len(p.entities) - n0
    p.add(FAST["splitter"], bx, by_, dir="west", priority="left")
    vx, vy, vd = b["v2"]
    n0 = len(p.entities)
    p.route((bx - 1, by_), (vx, vy), last=vd)
    retier(p, n0, fast)
    v2 = len(p.entities) - n0
    mx, my, md = b["mall"]
    n0 = len(p.entities)
    p.route((bx - 1, by_ + 1), (mx, my), last=md)
    retier(p, n0, fast)
    mall = len(p.entities) - n0
    info = {"kind": "trunk", "item": "iron-plate", "kept": kept, "science": science, "needs": [], "gives": {},
            "fuel_source": "electric", "b": {"to_v2": long_b + v2, "to_mall": mall, "split": [bx, by_]},
            "order": {"belt A": ["science lane: side of lane 8 at (8,-25), splitter priority",
                                 "bus lane 59 head (59,-152) and x-east-link's 12 depot chests on the way"],
                      "belt B": ["mall-1 inlet (150,-37), splitter priority", "v2 gate (222,-37)"]}}
    p.description = (f"East trunk: {kept} pieces of east-iron-1 taken over (coal takers at (56,-29),(56,-28) now fast inserters, the coal belt "
                     f"east to x={xa + 5}, the steel row to bus lane 41, the pole line; the plate row and the path north along x=94 to "
                     f"(59,-152) now fast belt). Belt A: a splitter at (93,{split_y}) with priority to the science lane, a fast belt "
                     f"({science['pieces']} pieces) to the side of lane 8 at ({sx},{sy}); the rest north to bus lane 59 past x-east-link's "
                     f"depot chests. Belt B (the plant's second output): north of the trunk west to a splitter at ({bx},{by_}), the v2 gate "
                     f"(222,-37) on one side, the mall-1 inlet (150,-37) on the other (priority). agent/expand.py")
    return p, finish(p, g, info, dry, quiet, extra={"replaces": ["east-iron-1"]})


# ---------------------------------------------------------------- fuel: coal by belt, never by hand

BURNERS = {"stone-furnace", "steel-furnace", "boiler", "burner-mining-drill", "burner-inserter"}


def coal_end(plan_name):
    """The tile after the end of a unit's coal belt (its coal_in head followed to the end):
    (tile, direction of the last piece), or None. Reads plans/PLAN.json."""
    q = layout.PLANS / f"{plan_name}.json"
    if not q.exists():
        return None
    d = json.loads(q.read_text(encoding="utf-8"))
    head = ((d.get("x") or {}).get("smelt") or {}).get("coal_in")
    if not head:
        return None
    belts = {(math.floor(e["x"]), math.floor(e["y"])): e for e in d["entities"] if "belt" in e["item"]}
    t, seen, e = tuple(head), set(), None
    while t in belts and t not in seen:
        seen.add(t)
        e = belts[t]
        dx, dy = STEP[e.get("dir", "north")]
        if e["item"].endswith("underground-belt") and e.get("ug") == "input":
            for j in range(1, 10):
                u = (t[0] + dx * j, t[1] + dy * j)
                if u in belts and belts[u]["item"].endswith("underground-belt"):
                    t = u
                    seen.add(t)
                    break
        t = (t[0] + dx, t[1] + dy)
    return (t, e.get("dir", "north")) if e else None


def fuel_unit(name, g, units, source, takers=(), dry=False, quiet=False):
    """plans/NAME.json: coal by belt to burner units that have none. The coal goes from tail to
    head: `source` is a unit whose coal belt is fed already (or a tile), its coal belt's end
    is continued to the coal head of the first unit in `units`, that one's end to the next...
    Each delivery belt ends on the tile north of the unit's coal head facing south: the head
    piece, with nothing behind it (the fuel chest's inserter), turns into a curve and carries
    both lanes. `takers`: inserters at the coal source (x, y, drop) raised to fast inserters
    in place (the builder upgrades the lower tier) so that the line carries the extra coal."""
    p = Plan(name, "")
    legs, need = [], 0.0
    start = coal_end(source) if isinstance(source, str) else (tuple(source), None)
    if not start:
        p.problems.append(f"fuel: {source} has no coal belt to continue")
        return p, None
    for u in units:
        q = json.loads((layout.PLANS / f"{u}.json").read_text(encoding="utf-8"))
        x = q.get("x") or {}
        head = (x.get("smelt") or {}).get("coal_in")
        if not head:
            p.problems.append(f"fuel: {u} has no coal head (x.smelt.coal_in)")
            return p, None
        at = (head[0], head[1] - 1)
        n0 = len(p.entities)
        # around woods: a builder stands beside each piece, and a tree there leaves no spot to walk to
        p.route(start[0], at, last="south", avoid=p.world.wild - {start[0], at})
        if p.problems:
            p.problems = []
            p.route(start[0], at, last="south")
        legs.append({"to": u, "from": list(start[0]), "into": list(at), "tiles": len(p.entities) - n0})
        need += x.get("coal_per_min") or 0
        nxt = coal_end(u)
        if not nxt:
            p.problems.append(f"fuel: {u}'s coal belt has no end to go on from")
            return p, None
        start = nxt
    for tx, ty, drop in takers:
        p.add("fast-inserter", tx, ty, drop=drop, replace=True)
    # a pole line is not needed: belts take no power
    info = {"kind": "fuel", "units": list(units), "source": source, "legs": legs, "coal_per_min": round(need, 1),
            "takers": [list(t) for t in takers], "needs": [source] if isinstance(source, str) else [], "gives": {},
            "fuel_source": "belt"}
    p.description = (f"Coal by belt to {', '.join(units)} ({need:.0f} coal/min at full work), from the end of "
                     f"{source}'s coal belt, each unit's coal belt end going on to the next unit's coal head "
                     f"({'; '.join(str(l['to']) + ': ' + str(l['tiles']) + ' pieces' for l in legs)})."
                     + (" The coal takers at " + ", ".join(f"({t[0]},{t[1]})" for t in takers) + " become fast inserters." if takers else "")
                     + " Nobody carries fuel by hand. agent/expand.py")
    return p, finish(p, g, info, dry, quiet)


def fuel_of(plan_name, x=None):
    """How a plan's burners get fuel: its own x.fuel_source, else "belt" when a fuel plan
    (kind fuel) delivers to it, else what its x says (a chain with a coal hub is a belt)."""
    x = x if x is not None else (json.loads((layout.PLANS / f"{plan_name}.json").read_text(encoding="utf-8")).get("x") or {})
    if x.get("fuel_source"):
        return x["fuel_source"]
    for q in layout.PLANS.glob("x-*.json"):
        f = json.loads(q.read_text(encoding="utf-8")).get("x") or {}
        if f.get("kind") == "fuel" and plan_name in f.get("units", []):
            return "belt"
    if x.get("kind") == "chain" and not x.get("fuel_chest"):
        return "belt"
    return None


def degrid(name, g, via=None, dry=False, quiet=False):
    """plans/NAME.json again, without its solar panels and accumulators (the user's rule:
    solar_ok), with a pole line from the unit to the grid: to the nearest pole of a plan in
    `via` (a plan on the grid), or, without `via`, to the nearest standing pole of another
    plan. Everything else of the plan stays exactly where it is (it stands)."""
    q = layout.PLANS / f"{name}.json"
    d = json.loads(q.read_text(encoding="utf-8"))
    x = d.get("x") or {}
    keep = [e for e in d["entities"] if e["item"] not in ("solar-panel", "accumulator")]
    gone = len(d["entities"]) - len(keep)
    p = Plan(name, d.get("description", ""))
    for e in keep:          # the plan's own entities, unchanged (they were checked when the unit was made)
        for c in p.footprint(e):
            p.tiles[c] = len(p.entities)
        p.entities.append(dict(e))
        p.order.append(0)
    mine = [(math.floor(e["x"]), math.floor(e["y"])) for e in keep if e["item"] == "small-electric-pole"]
    if via:
        theirs = [(math.floor(e["x"]), math.floor(e["y"])) for v in via
                  for e in json.loads((layout.PLANS / f"{v}.json").read_text(encoding="utf-8"))["entities"]
                  if e["item"].endswith("electric-pole")]
    else:
        own = set(mine)
        theirs = [t for t, nme in p.world.solid.items() if nme.endswith("electric-pole") and t not in own]
    link = None
    if theirs and mine:
        a, b = min(((m, t) for m in mine for t in theirs), key=lambda mt: math.dist(*mt))
        if math.dist(a, b) > 7:
            p.wire(a, b)
        link = {"from": list(a), "to": list(b), "tiles": round(math.dist(a, b), 1)}
    elif not via:
        p.problems.append(f"{name}: no grid pole to wire to")
    sol = x.get("solar") or {}
    info = {**x, "solar": None, "power": "grid" + (f", pole line {link['from']} -> {link['to']}" if link else ""),
            "panels_removed": gone, "panel_box": sol.get("box"), "fuel_source": fuel_of(name, x)}
    for k in ("entities", "iron", "copper", "kw"):
        info.pop(k, None)
    p.description = (d.get("description", "").split(" Power:")[0].rstrip(". ") + f". Power: the grid"
                     + (f" by a pole line from {tuple(link['from'])} to {tuple(link['to'])}" if link and link["tiles"] > 7 else "")
                     + (f" (through {', '.join(via)})" if via else "") + f"; its {gone} solar panels were taken out "
                     f"(solar only for remote small loads). agent/expand.py")
    extra = {k: v for k, v in d.items() if k not in ("name", "description", "entities", "x", "depots")}
    p.depots = d.get("depots") or []
    return p, finish(p, g, info, dry, quiet, extra=extra)


def fuel_problems(entities, info):
    """A plan with burner machines must say where their fuel comes from by belt (or pipe):
    info["fuel_source"] in ("belt", "electric") or a coal belt into the plan. Returns the problems."""
    burners = sorted({e["item"] for e in entities if e["item"] in BURNERS})
    if not burners:
        return []
    src = info.get("fuel_source")
    if src in ("belt", "electric"):
        return []
    return [f"burner machines ({', '.join(burners)}) and no fuel belt: fuel_source is {src or 'unset'} "
            f"(a fuel chest filled by hand is not a fuel source; bin/expand fuel)"]


# ---------------------------------------------------------------- command line

def _opt(args, flag, n=1, default=None, cast=int):
    if flag not in args:
        return default
    i = args.index(flag)
    vals = [cast(v) for v in args[i + 1:i + 1 + n]]
    return vals[0] if n == 1 else vals


def unit(args):
    g, cfg = Game(), config()
    kind, dry = args[0], "--dry" in args
    at = _opt(args, "--at", 2)
    name = next_name(kind)
    p = Plan(name, "")
    belt = cfg["belt"]
    if kind == "mine":
        patch = min(patches(), key=lambda r: abs(r["cx"] - at[0]) + abs(r["cy"] - at[1]))
        free = [cx for cx in strips(patch, cfg["strip"]) if claimed(p, patch, cx, cfg["strip"]) < 4]
        if not free:
            raise SystemExit(f"patch {patch['id']}: every strip has drills of a plan")
        cx = min(free, key=lambda c: abs(c - at[0]))
        m = mine(p, g, patch, cx, _opt(args, "--exit", default="north", cast=str), belt, cfg["strip"])
        home = nearest_pole(p, *m["pole"], reach=60)
        if home:
            p.wire(home, tuple(m["pole"]))
        info = {"kind": "mine", "patch": patch["id"], "strip": cx, "mine": m, "gives": {m["ore"]: m["ore_per_min"]},
                "limit": "drills" if m["drills"] * g.drill(m["ore"]) < g.belt(belt) else "belt",
                "powered": bool(home)}
        p.description = (f"Mine unit: {m['drills']} drills on {m['ore']} patch {patch['id']}, strip x={cx}; ore leaves at "
                         f"{m['out']} going {m['flow']}; power comes in at pole {m['pole']}. agent/expand.py")
    elif kind == "smelt":
        tier = _opt(args, "--tier", default=layout.best_tier("stone-furnace"), cast=str)
        s = smelt(p, g, at[0], at[1], _opt(args, "--n", default=24), _opt(args, "--rows", default=2), tier,
                  _opt(args, "--entry", default="west", cast=str), belt)
        home = nearest_pole(p, *s["pole"], reach=60)
        if home:
            p.wire(home, tuple(s["pole"]))
        item = _opt(args, "--item", default="iron-plate", cast=str)
        rate, why, limits = smelt_rate(g, s, item, belt=belt)
        info = {"kind": "smelt", "smelt": s, "gives": {item: round(rate)}, "limit": why,
                "coal_per_min": round(s["furnaces"] * g.coal(tier), 1), "powered": bool(home)}
        p.description = (f"Smelt column: {s['furnaces']} {tier}, up to {rate:.0f} {item}/min; ore in at {s['ore_in']}, "
                         f"coal in at {s['coal_in']}, plates out at {s['plates_out']}. agent/expand.py")
    elif kind == "trunk":
        pts = [at] + [args[i + 1:i + 3] for i, a in enumerate(args) if a == "--via"] + [_opt(args, "--to", 2)]
        pts = [tuple(int(v) for v in q) for q in pts]
        home = nearest_pole(p, *pts[0], reach=30)
        path = trunk(p, pts, belt)
        if home:
            trunk_poles(p, path, home, path[-1])
        info = {"kind": "trunk", "trunk_tiles": len(path), "powered": bool(home)}
        p.description = f"Trunk: belt from {pts[0]} to {pts[-1]}, {len(path)} tiles. agent/expand.py"
    elif kind == "supply":
        from . import status
        st = status.gather()
        item = _opt(args, "--item", default="iron-plate", cast=str)
        need = builders_need(g, st) * cfg["supply"]["margin"]
        k = _opt(args, "--chests") or max(2, min(cfg["supply"]["chests_max"], math.ceil(need / g.inserter("fast-inserter"))))
        dep = supply(p, g, tuple(at), _opt(args, "--dir", default="west", cast=str), k, item, cfg["supply"]["bar"], belt)
        home = nearest_pole(p, *dep["pole"], reach=60)
        if home:
            p.wire(home, tuple(dep["pole"]))
        p.depots = dep["depots"]
        info = {"kind": "supply", "depot_intake": dep["intake"], "builders_need": round(need), "plates_next": dep["next"],
                "powered": bool(home)}
        p.description = (f"Local depot: {k} chests of {item} filled by fast inserters from the belt at {at} "
                         f"(intake {dep['intake']}/min, builders take {need:.0f}/min). agent/expand.py")
    elif kind == "tap":
        name = _opt(args, "--name", default=None, cast=str) or next_name("tap")
        p, info = tap_unit(name, g, cfg, tuple(at), _opt(args, "--dir", default="west", cast=str), _opt(args, "--chests"),
                           _opt(args, "--item", default="iron-plate", cast=str), dry=dry, bar=_opt(args, "--bar"))
        if info:
            print(("(dry) " if dry else "") + report(name, info))
            print(p.description)
            print("config/depots.json:")
            for d in p.depots:
                print("  " + json.dumps(d) + ",")
            print(graph_line(name, info))
        else:
            print("\n".join(p.problems[:8]))
        return
    elif kind == "array":
        short = {"fast": "fast-transport-belt", "yellow": "transport-belt", "steel": "steel-furnace", "stone": "stone-furnace"}
        belt_ = _opt(args, "--belt", default="fast", cast=str)
        furn = _opt(args, "--furnace", default="steel", cast=str)
        name = next_name("array")
        p, info = array_unit(name, g, cfg, tuple(at), _opt(args, "--lanes", default=4), short.get(belt_, belt_), short.get(furn, furn),
                             _opt(args, "--item", default="iron-plate", cast=str), search="--search" in args, dry=dry)
        if info:
            print(("(dry) " if dry else "") + report(name, info))
            print(p.description)
            print(graph_line(name, info))
        else:
            print("\n".join(p.problems[:8]))
        return
    elif kind in ("cell", "chain", "radar", "solar"):
        if kind == "radar":
            name = next_name("radar")
            p, info = radar_unit(name, g, cfg, at=tuple(at) if at else None, dry=dry)
        elif kind == "solar":
            f_ = solar(p, at[0], at[1], _opt(args, "--panels", default=6), radar="--radar" in args)
            info = finish(p, g, {"kind": "solar", "solar": f_}, dry)
        else:
            patch = min((r for r in patches() if r["name"] in PLATE), key=lambda r: abs(r["cx"] - at[0]) + abs(r["cy"] - at[1]))
            cx = min(strips(patch, cfg["strip"]), key=lambda c: abs(c - at[0]))
            if kind == "chain":
                p, info = chain(name, g, cfg, patch, cx, cfg["hubs"][0], dry=dry)
            else:
                name = next_name(PLATE[patch["name"]].split("-")[0])
                p, info = cell(name, g, cfg, patch, cx, tier=_opt(args, "--tier", default=None, cast=str),
                               power=_opt(args, "--power", default="auto", cast=str), dry=dry)
        if info:
            print(("(dry) " if dry else "") + report(name, info))
            print(p.description)
            print(graph_line(name, info))
        else:
            print("\n".join(p.problems[:8]))
        return
    else:
        raise SystemExit(__doc__)
    info = finish(p, g, info, dry)
    if info:
        print(("(dry) " if dry else "") + report(name, info))
        print(p.description)
        for d in getattr(p, "depots", []):
            print("  depot: " + json.dumps(d))
        if not dry:
            print(graph_line(name, info))


def upgrade(args):
    """Furnaces of a smelt or chain plan replaced in place by a better tier."""
    g, cfg = Game(), config()
    src, tier = args[0], args[1]
    x = json.loads((layout.PLANS / f"{src}.json").read_text(encoding="utf-8"))["x"]
    s = x["smelt"]
    name = f"{src}-{tier.split('-')[0]}"
    p = Plan(name, f"{s['furnaces']} {tier} in place of the furnaces of {src} (the builder upgrades in place). agent/expand.py",
             reserve={q.stem for q in layout.PLANS.glob("*.json") if q.stem != src})
    smelt(p, g, s["x"], s["y"], s["n"], s["rows"], tier, s["entry"], cfg["belt"], replace=True)
    item = x.get("item", "iron-plate")
    m = x.get("mine") or {}
    # the ore of today's drills (mining productivity rises), not the number written when the unit was made
    ore_in = min(m["drills"] * g.drill(m.get("ore", "iron-ore")), g.belt(cfg["belt"])) if m.get("drills") else None
    rate, why, _ = smelt_rate(g, dict(s, tier=tier), item, ore_in=ore_in, belt=cfg["belt"])
    info = finish(p, g, {"kind": "upgrade", "of": src, "smelt": dict(s, tier=tier), "needs": [src], "fuel_source": fuel_of(src, x),
                         "gives": {item: round(rate - sum(x.get("gives", {}).values()))}, "limit": why}, "--dry" in args)
    if info:
        print(report(name, info))
        print(graph_line(name, info))


def handover(name, at, dry=False, quiet=False):
    """Cut a chain plan's ore trunk at the patch (2026-12-20, v2-feed-iron-2): its belt ends one
    tile before `at`, pointing at it; another plan takes the ore there. Only the ore trunk
    downstream of the cut leaves the plan. The trunk's poles stay (they power the mine from
    the column's grid), and so do the furnace column, its depot chests and its coal belt: the
    coal belt runs on through the column into x-coal-01 (x-copper-01, x-iron-01). Returns
    (plan entities, info, scrapped entities)."""
    q = layout.PLANS / f"{name}.json"
    d = json.loads(q.read_text(encoding="utf-8"))
    x = d["x"]
    m = x["mine"]
    out, flow = tuple(m["out"]), m["flow"]
    dx, dy = STEP[flow]
    at = tuple(at)
    last = (at[0] - dx, at[1] - dy)
    ents = d["entities"]
    belt_at = {(math.floor(e["x"]), math.floor(e["y"])): i for i, e in enumerate(ents)
               if layout.base(e["item"]) in layout.BELTS}
    stop = tuple(x["smelt"]["ore_in"])       # the trunk's last tile: the column's own ore belt stays
    trunk, t = [], out                       # the ore trunk from the mine's port to the column
    while t in belt_at and t not in trunk:
        trunk.append(t)
        if t == stop:
            break
        e = ents[belt_at[t]]
        sx, sy = STEP[e.get("dir", "north")]
        if layout.base(e["item"]) == "underground-belt" and e.get("ug") == "input":
            t = next((u for u in ((t[0] + sx * k, t[1] + sy * k) for k in range(1, 12)) if u in belt_at), None)
        else:
            t = (t[0] + sx, t[1] + sy)
    if last not in trunk:
        raise SystemExit(f"{name}: the ore trunk from {out} does not pass {last}")
    cut = set(trunk[trunk.index(last) + 1:])
    keep, scrap = [], []
    for i, e in enumerate(ents):
        t = (math.floor(e["x"]), math.floor(e["y"]))
        if t in cut and belt_at.get(t) == i:
            scrap.append(e)
            continue
        if t == last and belt_at.get(t) == i:
            e = dict(e, dir=flow)
        keep.append(e)
    info = dict(x, gives={m["ore"]: m["ore_per_min"]}, handover={"at": list(at), "item": m["ore"]},
                trunk_tiles=trunk.index(last) + 1)
    desc = (f"{m['drills']} drills on {m['ore']} patch {x['patch']} (strip x={x['strip']}): {m['ore_per_min']} ore/min "
            f"handed over at {at} (to v2-feed-iron-2). The ore trunk to the furnace column at "
            f"({x['smelt']['x']},{x['smelt']['y']}) was cut on 2026-12-20; the column, its depot and its coal belt "
            "(on to x-coal-01) stay. agent/expand.py")
    if not dry:
        body = ",\n".join("  " + json.dumps(e, ensure_ascii=False) for e in keep)
        extra = "".join(' %s: %s,\n' % (json.dumps(k), json.dumps(v, ensure_ascii=False))
                        for k, v in d.items() if k not in ("name", "description", "entities", "x"))
        write_atomic(q, '{\n "name": %s,\n "description": %s,\n "x": %s,\n%s "entities": [\n%s\n ]\n}\n' % (
            json.dumps(name), json.dumps(desc, ensure_ascii=False), json.dumps(info, ensure_ascii=False), extra, body))
    if not quiet:
        print(f"{name}: {len(keep)} entities stay, {len(scrap)} leave (the ore trunk past {last})")
    return keep, info, scrap


SIDE = {"north": ("west", "east"), "south": ("east", "west"), "east": ("north", "south"), "west": ("south", "north")}


def splitter_tiles(tl, d):
    """The two tiles of a splitter facing `d` whose top-left tile is `tl` (left tile first, as
    the splitter sees it)."""
    x, y = tl
    pair = [(x, y), (x + 1, y)] if d in ("north", "south") else [(x, y), (x, y + 1)]
    left = SIDE[d][0]
    lx = min(pair, key=lambda t: STEP[left][0] * -t[0] + STEP[left][1] * -t[1])
    return [lx] + [t for t in pair if t != lx]


def _cells(e):
    """The tiles of a saved plan entity (layout.SIZE; a rail item has none here)."""
    if e["item"] not in layout.SIZE or e["item"] in layout.RAIL_ITEMS:
        return [(math.floor(e["x"]), math.floor(e["y"]))]
    w, h = layout.SIZE[e["item"]]
    if e.get("dir", "north") in ("east", "west") and w != h:
        w, h = h, w
    x, y = round(e["x"] - w / 2), round(e["y"] - h / 2)
    return [(x + i, y + j) for i in range(w) for j in range(h)]


def splice(ents, tl, d, priority=None, item="splitter", tiles=None):
    """Put a splitter facing `d` (top-left tile `tl`) into a belt of `ents` in place: the belt
    that runs `d` on one of its two tiles becomes the splitter (same index, so a Plan's order
    stays), the other tile must hold nothing of `ents`. `tiles`: a Plan's tile index, updated.
    The splitter takes the belt's tier. Returns (entities, problems). Already there: no change."""
    a, b = splitter_tiles(tl, d)
    x, y = tl
    w = 2 if d in ("north", "south") else 1
    centre = (x + w / 2, y + (3 - w) / 2)
    at = {}
    for i, e in enumerate(ents):
        for t in _cells(e):
            at.setdefault(t, []).append(i)
    here = [i for t in (a, b) for i in at.get(t, [])]
    if any(layout.base(ents[i]["item"]) == "splitter" and (ents[i]["x"], ents[i]["y"]) == centre for i in here):
        return ents, []
    belts = [i for i in here if layout.base(ents[i]["item"]) == "transport-belt" and ents[i].get("dir", "north") == d]
    if len(belts) != 1 or len(set(here)) != 1:
        return ents, [f"splice at {tl} {d}: one belt running {d} and nothing else is needed on {a} {b} "
                      f"(found {[ents[i]['item'] + ' ' + ents[i].get('dir', '') for i in sorted(set(here))]})"]
    i = belts[0]
    tier = ents[i]["item"].replace("transport-belt", "")
    out = list(ents)
    out[i] = {"item": (tier + "splitter") if item == "splitter" else item, "x": centre[0], "y": centre[1], "dir": d,
              **({"priority": priority} if priority else {})}
    if tiles is not None:
        for t in (a, b):
            tiles[t] = i
    return out, []


def save_plan(q, d):
    """Write a plan file in the layout save() uses: one entity a line."""
    name = d["name"]
    body = ",\n".join("  " + json.dumps(e, ensure_ascii=False) for e in d["entities"])
    extra = "".join(' %s: %s,\n' % (json.dumps(k), json.dumps(v, ensure_ascii=False))
                    for k, v in d.items() if k not in ("name", "description", "entities", "x"))
    write_atomic(q, '{\n "name": %s,\n "description": %s,\n "x": %s,\n%s "entities": [\n%s\n ]\n}\n' % (
        json.dumps(name), json.dumps(d.get("description", ""), ensure_ascii=False),
        json.dumps(d.get("x", {}), ensure_ascii=False), extra, body))


def tap_plan(name, tl, d, priority, dry=False, quiet=False):
    """bin/expand splice PLAN X Y DIR [left|right]: a splitter put into a belt of a saved plan
    (the plan that owns the belt places it; another plan takes its free output). The east plant
    keeps its taps when regenerated (EAST["taps"], applied in plant())."""
    q = layout.PLANS / f"{name}.json"
    doc = json.loads(q.read_text(encoding="utf-8"))
    ents, problems = splice(doc["entities"], tuple(tl), d, priority)
    if problems:
        raise SystemExit("; ".join(problems))
    changed = ents is not doc["entities"]
    if changed and not dry:
        doc["entities"] = ents
        save_plan(q, doc)
    if not quiet:
        print(f"{name}: " + (("(dry) " if dry else "") + f"splitter at {tuple(tl)} facing {d}"
                             + (f", priority {priority}" if priority else "") if changed else "the splitter is there already"))
    return ents


def share(name, dry=False, quiet=False):
    """A unit's builders take a share of its plates, not all of them (2026-12-20). chain() puts
    the depot chests along the plate belt right after the furnaces (supply()): fast inserters
    that fill first, so nothing went on past them while builders kept emptying the chests
    (x-iron-01 sent 0 of its 330 plates/min to v2-cell-1a). Here a splitter takes the depot
    row's first tile: one output runs on along the row past the chests to its end (a dead end:
    full chests stop that output and the splitter sends everything to the other), the other
    leaves the row sideways through the first two chest places of the first side and is the
    unit's new plates_next. The builders get at most half while they draw, the rest always
    goes on. Returns (entities, info, problems); the plan file is rewritten unless dry."""
    q = layout.PLANS / f"{name}.json"
    d = json.loads(q.read_text(encoding="utf-8"))
    x = d["x"]
    s = x.get("smelt") or {}
    if x.get("share"):
        return d["entities"], x, []
    if not s.get("plates_out") or not d.get("depots"):
        return d["entities"], x, [f"{name}: no depot row after the furnaces (smelt.plates_out, depots)"]
    head, flow = tuple(s["plates_out"]), s["out_dir"]
    side = "north" if STEP[flow][0] else "west"                     # supply(): the first side
    fx, fy = STEP[flow]
    sx, sy = STEP[side]
    nxt = (head[0] + fx, head[1] + fy)                              # the row's second tile
    # take out the first side's inserter and chest at the row's first two tiles
    drop = {(t[0] + k * sx, t[1] + k * sy) for t in (head, nxt) for k in (1, 2)}
    gone, keep = [], []
    for e in d["entities"]:
        t = (math.floor(e["x"]), math.floor(e["y"]))
        if t in drop:
            gone.append(e)
        else:
            keep.append(e)
    if sorted(e["item"] for e in gone) != ["fast-inserter", "fast-inserter", "iron-chest", "iron-chest"]:
        return d["entities"], x, [f"{name}: expected 2 fast inserters and 2 chests beside {head}..{nxt}, found {[e['item'] for e in gone]}"]
    # the splitter faces the row's flow; its tiles are the head and the tile beside it on `side`
    tl = (min(head[0], head[0] + sx), min(head[1], head[1] + sy))
    keep, problems = splice(keep, tl, flow, None)
    if problems:
        return d["entities"], x, problems
    belt = next(e["item"] for e in keep if layout.base(e["item"]) == "transport-belt")
    out1 = (nxt[0] + sx, nxt[1] + sy)                               # the splitter's output on `side`
    keep.append({"item": belt, "x": out1[0] + 0.5, "y": out1[1] + 0.5, "dir": side})
    keep.append({"item": belt, "x": out1[0] + sx + 0.5, "y": out1[1] + sy + 0.5, "dir": side})
    new_next = [out1[0] + 2 * sx, out1[1] + 2 * sy]
    chests = {(e["x"], e["y"]) for e in gone if "chest" in e["item"]}
    depots = [dp for dp in d["depots"] if tuple(dp["chest"]) not in chests]
    g = Game()
    info = dict(x, plates_next=new_next, depot_intake=round(len(depots) * g.inserter("fast-inserter")),
                share={"splitter": list(tl), "dir": flow, "chests": len(depots), "row_end": list(x["plates_next"]),
                       "note": "the builders' row is one output of a splitter: at most half while they draw"})
    desc = d["description"].split(" Builders' share:")[0] + (
        f" Builders' share: a splitter at {tl} facing {flow} sends one output past {len(depots)} depot chests "
        f"(a dead end), the other on from {tuple(new_next)} (agent/expand.py share, 2026-12-20).")
    d.update(entities=keep, depots=depots, x=info, description=desc)
    if not dry:
        save_plan(q, d)
    if not quiet:
        print(f"{name}: splitter at {tl} facing {flow}; {len(depots)} depot chests on its {flow} output (was "
              f"{len(depots) + len(chests)}); plates go on from {tuple(new_next)}; scrap "
              f"{', '.join(e['item'] + ' (%g,%g)' % (e['x'], e['y']) for e in gone)}")
    return keep, info, []


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        sys.exit(__doc__)
    cmd = args.pop(0)
    if cmd == "handover":          # bin/expand handover PLAN X Y [--dry]: cut a chain's ore trunk (v2 feeds)
        _, _, scrap = handover(args[0], (int(args[1]), int(args[2])), dry="--dry" in args)
        if scrap:
            xs = [e["x"] for e in scrap]
            ys = [e["y"] for e in scrap]
            print(f"scrap: {len(scrap)} belts, box {math.floor(min(xs))} {math.floor(min(ys))} {math.ceil(max(xs))} {math.ceil(max(ys))}")
        return
    if cmd == "share":             # bin/expand share PLAN [--dry]: the builders' depot row behind a splitter
        _, _, problems = share(args[0], dry="--dry" in args)
        if problems:
            sys.exit("; ".join(problems))
        return
    if cmd == "lanes":             # bin/expand lanes PLAN [--dry]: a two-row column's plates on both lanes
        two_lanes(args[0], dry="--dry" in args)
        return
    if cmd == "splice":            # bin/expand splice PLAN X Y DIR [left|right] [--dry]: a splitter into a belt
        rest = [a for a in args if not a.startswith("--")]
        tap_plan(rest[0], (int(rest[1]), int(rest[2])), rest[3], rest[4] if len(rest) > 4 else None, dry="--dry" in args)
        return
    if cmd == "unit":
        unit(args)
    elif cmd == "upgrade":
        upgrade(args)
    elif cmd == "check":
        sys.exit(1 if check(args or sorted(q.stem for q in layout.PLANS.glob("x-*.json"))) else 0)
    elif cmd == "next":
        t = time.time()
        made = next_units(_opt(args, "--n", default=1), "--save" in args, _opt(args, "--item", default=None, cast=str))
        for name, info in made:
            print(("" if "--save" in args else "(dry) ") + report(name, info))
            if info.get("warn"):
                print("  !! " + info["warn"])
        if made:
            print("config/plan-graph.json, \"plans\":")
            for name, info in made:
                print(graph_line(name, info))
            deps = [d for name, info in made for d in json.loads((layout.PLANS / f"{name}.json").read_text(encoding="utf-8")).get("depots", [])] if "--save" in args else []
            if deps:
                print("config/depots.json (local depot chests):")
                for d in deps:
                    print("  " + json.dumps(d) + ",")
        g, cfg = Game(), config()
        _, blocked = candidates(g, cfg)
        for b in blocked:
            print("  blocked: " + b)
        print(f"({time.time() - t:.1f} s)")
    elif cmd in ("patch", "all-iron", "all"):
        t = time.time()
        save = "--save" in args
        drop = tuple((_opt(args, "--drop", default="", cast=str) or "").split(",")) if "--drop" in args else ()
        if cmd == "patch":
            g, cfg = Game(), config()
            pid = int(args[0])
            patch = next((r for r in patches() if r["id"] == pid), None)
            if not patch:
                sys.exit(f"no ore patch {pid} in the atlas (bin/atlas patches)")
            name = next_name("patch")
            p, info = patch_plan(name, g, cfg, patch, dry=not save, drop=drop)
            made, left = ([(name, info)] if info else []), ([] if info else p.problems[:6])
        else:
            made, left = all_patches(save, _opt(args, "--ore", default="iron-ore", cast=str), limit=_opt(args, "--n"), drop=drop)
        for name, info in made:
            print(("" if save else "(dry) ") + patch_row(name, info))
        for l in left:
            print("  left out: " + l)
        if made and save:
            print("config/plan-graph.json, \"plans\":")
            for name, info in made:
                print(graph_line(name, info))
            print("depots and feeders: the \"depots\" and \"feeders\" lists of each plan file")
        print(f"({time.time() - t:.1f} s)")
    elif cmd == "east":
        # The switch-over in three steps (docs/expand.md):
        #   bin/expand east --save            stage A (x-east-plant-a), x-east-trunk, x-east-link
        #   bin/expand east --save --switch   x-east-plant itself (it replaces stage A and the old rows)
        #   bin/expand east --save --feed     rocket-feed without its east part (after the old rows are gone)
        g, cfg = Game(), config()
        save, switch, feed = "--save" in args, "--switch" in args, "--feed" in args
        p, info = east_plant(g, cfg, dry=not (save and switch))
        if info:
            print(("" if save and switch else "(dry) ") + report(p.name, info))
            print(p.description)
            print(graph_line(p.name, info))
            if not switch:
                east_stage(g, cfg, dry=not save, plant_plan=p)
        else:
            print(f"{p.name}: " + "; ".join(p.problems[:8]))
        east_feed(g, cfg, dry=not (save and feed))
        for fn in (east_trunk, east_link):
            p, info = fn(g, cfg, dry=not save)
            if info:
                print(("" if save else "(dry) ") + report(p.name, info))
                print(p.description)
                print(graph_line(p.name, info))
            else:
                print(f"{p.name}: " + "; ".join(p.problems[:8]))
    elif cmd == "fuel":
        g = Game()
        save = "--save" in args
        units = [a for a in args if not a.startswith("--")]
        src = _opt(args, "--from", default=None, cast=str)
        if not src or not units:
            sys.exit("bin/expand fuel UNIT... --from PLAN [--taker X,Y,DROP ...] [--save]")
        units = [u for u in units if u != src]
        takers = [tuple(int(v) if v.lstrip("-").isdigit() else v for v in t.split(",")) for t in
                  [args[i + 1] for i, a in enumerate(args) if a == "--taker"]]
        units = [u for u in units if u not in {",".join(map(str, t)) for t in takers}]
        name = _opt(args, "--name", default=None, cast=str) or next_name("coal")
        p, info = fuel_unit(name, g, units, src, takers=takers, dry=not save)
        if info:
            print(("" if save else "(dry) ") + report(name, info))
            print(p.description)
            print(graph_line(name, info))
    elif cmd == "degrid":
        g = Game()
        name = args[0]
        via = (_opt(args, "--via", default="", cast=str) or "").split(",") if "--via" in args else None
        p, info = degrid(name, g, via=[v for v in via if v] if via else None, dry="--save" not in args)
        if info:
            print(("" if "--save" in args else "(dry) ") + report(name, info))
            print(p.description)
            print(f"panels out: {info['panels_removed']}; then bin/build scrap over {info['panel_box']}")
    elif cmd == "table":
        print_table(tuple(a for a in args if a in ORES) or ("iron-ore", "copper-ore"))
    elif cmd == "status":
        print_status()
    elif cmd == "targets":
        print_targets("science" if "science" in args else "iron")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
