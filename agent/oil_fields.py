"""Every charted oil field: what it gives, what we need, and one plan per field that brings its
crude home (docs/oil.md, "Every field").

  bin/oil fields [--home X Y]        the table: wells, crude/s now and later, route length, nests,
                                     against 300 / 1,000 / 3,000 blue packs a minute
  bin/oil field ID [--to PLAN] [--save] [-q]
                                     pumpjacks on every well of field ID (an id of `bin/atlas oil` or
                                     a name oil-f-X-Y), a crude trunk with pumps to the crude header
                                     of refinery block PLAN (default: the block the field is assigned
                                     to), a pole line from the grid; prints the bill and the check
  bin/oil all-fields [--save] [-q]   the same for every field in ASSIGN (config of this module)
  bin/oil tie NAME [--save] [-q]     a pipe that joins two standing crude networks (TIES of this
                                     module); prints the joined segment, its extent and its pumps

Offline except `fields --live`: the map is runtime/world.db (patch table of `bin/atlas build`).

Numbers (read from the game 2026-12-19, 2.1.25, see docs/oil.md):
- a pumpjack makes amount / 300,000 x 10 crude/s; every cycle (one a second) takes 10 off the
  well (36,000 an hour = 1.2 crude/s an hour), never below 60,000 (20 % = 2 crude/s);
  mining productivity adds output without taking more.
- 2.x pipes: a connected run of pipes is one fluid segment that moves fluid with no loss over its
  length, but it stops flowing once it spreads over more than 320 x 320 tiles (utility constant
  default_pipeline_extent, read from the game: 320). A pump splits segments and moves at most
  1,200/s (get_pumping_speed() = 20 a tick). So a trunk is legs of at most LEG tiles a side with
  one pump between legs: 1,200/s whatever its length; two trunks carry twice that.
"""
import functools
import heapq
import json
import math
import sys
from collections import defaultdict

from .layout import OPPOSITE, PLANS, STEP  # noqa: F401

WELL_FULL = 300000          # crude-oil normal amount: 100 % = 10 crude/s
WELL_FLOOR = 60000          # 20 %: a well never yields less than 2/s
CYCLE_TAKE = 10             # amount taken a cycle (infinite_depletion_amount)
CYCLES_PER_S = 1.0          # pumpjack mining speed 1, crude mining time 1
PUMP_RATE = 1200.0          # crude/s through one pump (game: 20 a tick)
EXTENT = 320                # default_pipeline_extent (game)
LEG = EXTENT - 2 * 32       # a trunk leg's bounding box side at most: a chunk of room for detours each side
CHUNK = 32
BLUE_GAS = 37.5             # petroleum gas a blue pack: 3 plastic (10 gas each) + 1/2 sulfur (15 gas each)


def db():
    from . import world
    return world.connect()


# --- processing: gas per crude, from the recipes ---------------------------------------------

def recipes():
    from .oil import PROTOS
    names = ["basic-oil-processing", "advanced-oil-processing", "heavy-oil-cracking", "light-oil-cracking",
             "plastic-bar", "sulfur"]
    return {n: PROTOS.recipe(n) for n in names}


def _amounts(r, key):
    return {x[1]: x[2] for x in r[key]}


def gas_per_crude(advanced=True, cracking=True):
    """Petroleum gas a unit of crude gives: basic processing, or advanced with every heavy and
    light oil cracked to gas."""
    R = recipes()
    if not advanced:
        r = R["basic-oil-processing"]
        return _amounts(r, "products")["petroleum-gas"] / _amounts(r, "ingredients")["crude-oil"]
    a = R["advanced-oil-processing"]
    crude = _amounts(a, "ingredients")["crude-oil"]
    out = _amounts(a, "products")
    gas, heavy, light = out["petroleum-gas"], out["heavy-oil"], out["light-oil"]
    if cracking:
        h = R["heavy-oil-cracking"]
        light += heavy * _amounts(h, "products")["light-oil"] / _amounts(h, "ingredients")["heavy-oil"]
        l = R["light-oil-cracking"]
        gas += light * _amounts(l, "products")["petroleum-gas"] / _amounts(l, "ingredients")["light-oil"]
    return gas / crude


def crude_per_blue(advanced=True):
    return BLUE_GAS / gas_per_crude(advanced)


# --- the fields --------------------------------------------------------------------------------

def mining_productivity(con):
    n = 0
    for name, done in con.execute("select name, researched from tech where name like 'mining-productivity-%'"):
        n += 1 if done else 0
    return 0.1 * n


def fields(con=None):
    """Oil fields of the atlas: [{id, name, wells: [(x, y, amount)], cx, cy, box, nest_dist, nest, spawners, partial}]."""
    con = con or db()
    out = []
    for (pid, cx, cy, x1, y1, x2, y2, nd, nx, ny, ns, partial) in con.execute(
            "select id, cx, cy, x1, y1, x2, y2, nest_dist, nest_x, nest_y, nest_spawners, partial "
            "from patch where kind = 'oil' order by amount desc"):
        wells = [(x, y, a) for x, y, a in con.execute(
            "select x, y, amount from resource where name = 'crude-oil' and x between ? and ? and y between ? and ?",
            (x1, x2, y1, y2))]
        out.append({"id": pid, "name": field_name(cx, cy), "wells": sorted(wells), "cx": cx, "cy": cy,
                    "box": (x1, y1, x2, y2), "nest_dist": nd, "nest": (nx, ny), "spawners": ns, "partial": partial})
    return out


def field_name(cx, cy):
    f = lambda v: ("m" if v < 0 else "") + str(abs(int(round(v))))
    return f"oil-f-{f(cx)}-{f(cy)}"


def find_field(key, con=None):
    fs = fields(con)
    for f in fs:
        if str(f["id"]) == str(key) or f["name"] == key or f["name"] == f"oil-f-{key}":
            return f
    raise SystemExit(f"no oil field {key!r}: one of " + ", ".join(f"{f['id']} {f['name']}" for f in fs))


def rate(amounts, hours=0.0, productivity=0.0):
    """Crude/s of wells with these amounts after `hours` of pumping (every well pumped)."""
    take = CYCLE_TAKE * CYCLES_PER_S * 3600 * hours
    return sum(max(a - take, WELL_FLOOR) for a in amounts) / WELL_FULL * 10 * (1 + productivity)


def mean_rate(amounts, hours, productivity=0.0, steps=40):
    return sum(rate(amounts, hours * (k + 0.5) / steps, productivity) for k in range(steps)) / steps


def hours_to_floor(amounts):
    return max(0.0, (max(amounts) - WELL_FLOOR) / (CYCLE_TAKE * CYCLES_PER_S * 3600))


# --- coarse routes over charted chunks ----------------------------------------------------------

class Chunks:
    """Charted chunks with a cost each: water, nests, buildings. A* between tiles."""

    def __init__(self, con=None, own=()):
        """`own`: tiles of entities that are ours to keep (a plan regenerated over itself): they
        do not make a chunk busy."""
        con = con or db()
        self.charted = {(a, b) for a, b in con.execute("select cx, cy from charted")}
        from . import world
        assert CHUNK == 32   # water_chunk counts per 32-tile chunk
        self.water = defaultdict(int, world.water_chunks(con))
        self.nests = [(x, y) for x, y in con.execute(
            "select x, y from entity where force = 'enemy' and type = 'unit-spawner'")]
        # Grid cells as wide as the farthest distance cost() asks about (guard + a chunk), so the
        # 3 x 3 cells around a point hold every nest that matters.
        self.cell = nest_rules()[1] + CHUNK
        grid = defaultdict(list)
        for x, y in self.nests:
            grid[(int(x // self.cell), int(y // self.cell))].append((x, y))
        self.nest_grid = grid
        self.busy = defaultdict(int)
        for (cx, cy, n) in con.execute(f"select cast(x / {CHUNK} as int) - (x < 0), cast(y / {CHUNK} as int) - (y < 0), count(*) "
                                       "from entity where force = 'player' group by 1, 2"):
            self.busy[(cx, cy)] = n
        for t in own:
            c = (math.floor(t[0] / CHUNK), math.floor(t[1] / CHUNK))
            self.busy[c] = max(0, self.busy[c] - 1)

    def nest_distance(self, x, y):
        gx, gy = int(x // self.cell), int(y // self.cell)
        best = 1e9
        for a in (-1, 0, 1):
            for b in (-1, 0, 1):
                for n in self.nest_grid.get((gx + a, gy + b), ()):
                    best = min(best, math.dist((x, y), n))
        return best

    def cost(self, c):
        if c not in self.charted:
            return None
        x, y = c[0] * CHUNK + CHUNK / 2, c[1] * CHUNK + CHUNK / 2
        k = 1.0 + 3.0 * self.water[c] / (CHUNK * CHUNK)   # by the chunk's share of water
        d = self.nest_distance(x, y)
        block, guard = nest_rules()
        if d < block - CHUNK / 2:
            return None                      # through a nest: never (the chunk's centre; tiles are checked later)
        if d < guard + CHUNK:
            k += 4.0 * (guard + CHUNK - d) / (guard + CHUNK)   # pumps and poles near nests get attacked
        k += min(self.busy[c], 400) / 400    # through the base: slower to lay, but allowed
        return k

    def path(self, a, b):
        """Chunk centres (tiles) from tile a to tile b, or None. The ends may be uncharted
        neighbours (a field on the map's edge)."""
        ca = (math.floor(a[0] / CHUNK), math.floor(a[1] / CHUNK))
        cb = (math.floor(b[0] / CHUNK), math.floor(b[1] / CHUNK))
        h = lambda c: math.hypot(c[0] - cb[0], c[1] - cb[1])
        best, prev = {ca: 0.0}, {}
        heap = [(h(ca), 0.0, ca)]
        while heap:
            _, g, c = heapq.heappop(heap)
            if c == cb:
                out = [c]
                while c in prev:
                    c = prev[c]
                    out.append(c)
                return [(q[0] * CHUNK + 16, q[1] * CHUNK + 16) for q in reversed(out)]
            if g > best.get(c, 1e18):
                continue
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    if not (dx or dy):
                        continue
                    n = (c[0] + dx, c[1] + dy)
                    k = 0.0 if n == cb else self.cost(n)
                    if k is None:
                        continue
                    step = math.hypot(dx, dy) * (k if n != cb else 1.0)
                    if g + step < best.get(n, 1e18):
                        best[n], prev[n] = g + step, c
                        heapq.heappush(heap, (g + step + h(n), g + step, n))
        return None


def path_length(pts):
    """Tiles of pipe along a chunk path (pipes run along rows and columns)."""
    return sum(abs(b[0] - a[0]) + abs(b[1] - a[1]) for a, b in zip(pts, pts[1:]))


# --- the table ---------------------------------------------------------------------------------

DEFAULT_HOME = (0, 250)     # the refinery district south of the base (docs/oil.md); see agent/oil_block.py


def home_point():
    try:
        from .oil_block import district_home
        return district_home()
    except Exception:
        return DEFAULT_HOME


def table(home=None, lines=None):
    con = db()
    home = home or home_point()
    mp = mining_productivity(con)
    ch = Chunks(con)
    fs = fields(con)
    out = lines if lines is not None else []
    out.append(f"oil fields of the atlas (world.db), every well pumped; mining productivity now +{mp * 100:.0f}%; "
               f"route = pipe tiles along charted chunks to the refinery district at {home}")
    out.append("")
    out.append("| id | name | centre | wells | crude/s now | +prod | after 4 h | after 10 h | mean of 10 h | floor | "
               "h to floor | route (tiles) | pumps | nearest nest (tiles, spawners) | notes |")
    out.append("| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |")
    tot = defaultdict(float)
    for f in fs:
        am = [w[2] for w in f["wells"]]
        if not am:
            continue
        pts = ch.path((f["cx"], f["cy"]), home)
        length = path_length(pts) if pts else None
        pumps = math.ceil(length / LEG) if length else None
        r0, rp = rate(am), rate(am, 0, mp)
        r4, r10, m10, fl = rate(am, 4, mp), rate(am, 10, mp), mean_rate(am, 10, mp), rate(am, 1e6, mp)
        for k, v in (("now", r0), ("prod", rp), ("4", r4), ("10", r10), ("mean", m10), ("floor", fl)):
            tot[k] += v
        note = []
        if f["partial"]:
            note.append("runs into uncharted ground")
        if f["nest_dist"] is not None and f["nest_dist"] < nest_rules()[1]:
            note.append("clear the nest first")
        if length is None:
            note.append("no charted route")
        out.append(f"| {f['id']} | {f['name']} | ({f['cx']:.0f},{f['cy']:.0f}) | {len(am)} | {r0:.1f} | {rp:.1f} | {r4:.1f} | "
                   f"{r10:.1f} | {m10:.1f} | {fl:.1f} | {hours_to_floor(am):.1f} | "
                   f"{length if length is not None else '-'} | {pumps if pumps is not None else '-'} | "
                   f"{f['nest_dist']:.0f} ({f['spawners']}) | {'; '.join(note)} |")
    out.append(f"| | **all** | | {sum(len(f['wells']) for f in fs)} | **{tot['now']:.0f}** | {tot['prod']:.0f} | {tot['4']:.0f} | "
               f"{tot['10']:.0f} | {tot['mean']:.0f} | **{tot['floor']:.0f}** | | | | | |")
    out.append("")
    adv, basic = crude_per_blue(True), crude_per_blue(False)
    out.append(f"one blue pack = {BLUE_GAS} gas = {adv:.1f} crude (advanced processing, all heavy and light oil cracked) "
               f"or {basic:.1f} crude (basic processing)")
    out.append("")
    out.append("| blue/min | crude/s advanced | crude/s basic | x the map now | x the map in 10 h | x the floor | "
               "wells at the floor | plastic/s | sulfur/s | coal/min (plastic) | refineries (adv) |")
    out.append("| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for spm in (300, 1000, 3000):
        c_adv, c_bas = spm / 60 * adv, spm / 60 * basic
        out.append(f"| {spm:,} | {c_adv:,.0f} | {c_bas:,.0f} | {c_adv / tot['prod']:.2f} | {c_adv / tot['10']:.2f} | "
                   f"{c_adv / tot['floor']:.1f} | {math.ceil(c_adv / (2 * (1 + mp))):,} | {spm / 60 * 3:.0f} | "
                   f"{spm / 60 / 2:.1f} | {spm * 1.5:,.0f} | {math.ceil(c_adv / 20):,} |")
    return out


def main_fields(args):
    home = None
    if "--home" in args:
        i = args.index("--home")
        home = (float(args[i + 1]), float(args[i + 2]))
    print("\n".join(table(home)))


def own_problems(p):
    """p.check() without the pipe-pair problems of other plans' tiles."""
    import re
    out = []
    for q in p.check():
        m = re.search(r"at \((-?\d+), (-?\d+)\)", q)
        if ("dives into" in q or "no partner" in q) and m and (int(m.group(1)), int(m.group(2))) not in p.tiles:
            continue
        out.append(q)
    return out


# Field -> the refinery unit whose crude header it feeds. Wave 1 (300 blue/min, units 0-2 of
# agent/oil_block.py, about 67 crude/s each): the strongest charted field on each side.
ASSIGN = {"oil-f-m166-m1380": "oil-block-1",     # N, 11 wells, 230/s -> unit of v2-cell-1b (west)
          "oil-f-m325-1263": "oil-block-2",      # SSW, 5 wells, 103/s -> unit of v2-cell-1c (south)
          "oil-f-1298-693": "oil-block-0"}       # ESE, 5 wells, 94/s -> unit of v2-cell-1a (south-east)


def main(args):
    if args[0] == "fields":
        return main_fields(args[1:])
    if args[0] in ("field", "all-fields"):
        keys = [a for a in args[1:] if not a.startswith("-")]
        to = None
        if "--to" in args:
            to = args[args.index("--to") + 1]
            keys = [k for k in keys if k != to]
        todo = [find_field(k) for k in keys] if args[0] == "field" else [find_field(k) for k in ASSIGN]
        failed = False
        for f in todo:
            target = to or ASSIGN.get(f["name"])
            if not target:
                raise SystemExit(f"{f['name']}: no --to PLAN and no entry in ASSIGN")
            p = field_plan(f, target)
            if p.problems:
                if "-q" not in args:
                    print(p.draw())
                print(f"{p.name}: cannot lay this out:\n  " + "\n  ".join(p.problems))
                failed = True
                continue
            if "-q" not in args:
                print(p.draw())
            print(p.name, len(p.entities), "entities:", p.bill())
            print(p.description)
            if "--save" in args:
                print(p.save(**p.meta))
                from . import oil2
                probs = oil2.check_files([p.name], verbose=False)
            else:
                probs = own_problems(p)
            print("check:", "; ".join(probs) if probs else "ok")
        sys.exit(1 if failed else 0)
    if args[0] == "tie":
        return main_tie(args[1:])
    raise SystemExit(__doc__)


# --- power from the grid ------------------------------------------------------------------------

def standing_poles(world, near, ring=None):
    """Poles that stand (world.db, any kind): [((x, y), wire reach)], nearest `near` first."""
    from .oil import PROTOS
    out = []
    for name, x, y in world.db.execute("select name, x, y from entity where type = 'electric-pole' and force = 'player'"):
        proto = PROTOS.entity(name)
        out.append(((x, y), proto["wire"] if proto else 7.5, math.dist((x, y), near)))
    return [(c, w) for c, w, _ in sorted(out, key=lambda t: t[2])]


def grid_link(p, to, item="small-electric-pole"):
    """Small poles from the nearest standing pole of the grid to tile `to` (a pole of the plan).
    The first new pole stands within wire reach of the standing one (any kind of pole)."""
    from .oil import PROTOS
    reach = PROTOS.entity(item)["wire"]
    for centre, wire in standing_poles(p.world, to)[:5]:
        r = int(min(reach, wire))
        spots = [(math.floor(centre[0]) + dx, math.floor(centre[1]) + dy) for dx in range(-r, r + 1) for dy in range(-r, r + 1)]
        spots = [t for t in spots if math.dist((t[0] + 0.5, t[1] + 0.5), centre) <= min(reach, wire) - 0.5 and p._can(*t)]
        if not spots:
            continue
        start = min(spots, key=lambda t: abs(t[0] - to[0]) + abs(t[1] - to[1]))
        before = len(p.problems)
        p.wire(start, to)
        if len(p.problems) == before:
            return centre
        del p.problems[before:]
    p.problems.append(f"no pole line from the grid to {to}")
    return None


# --- a field's plan: pumpjacks, trunk with pumps, poles ------------------------------------------

@functools.lru_cache(maxsize=1)
def nest_rules():
    """Distances to nests the expansion rules use (config/expand.json): never closer than
    nest_block; a guard is due closer than nest_guard. Shared with agent/expand.py."""
    try:
        from .paths import ROOT
        c = json.loads((ROOT / "config" / "expand.json").read_text(encoding="utf-8"))
        return float(c.get("nest_block", 72)), float(c.get("nest_guard", 120))
    except (OSError, ValueError):
        return 72.0, 120.0


# Nothing of a field plan (pumpjack, pipe, pump, pole) stands closer than this to a spawner or a
# worm: small worms reach 25 tiles (wiki 敵), spitters about 13-16 and a nest's units come out to
# anything polluting or built near it. Bigger worms keep their range + WORM_MARGIN.
NEST_CLEAR = 40.0
WORM_MARGIN = 15.0
REUSE = 0.5                 # extra cost a trunk tile pays where nothing of the plan's last version stands
WORM_RANGE = {"small-worm-turret": 25, "medium-worm-turret": 30, "big-worm-turret": 38, "behemoth-worm-turret": 48}


def _runtime_nests():
    """Nests of runtime/threat-nests.json and runtime/explore-danger.json: [(x, y, slack)]; the
    scouts' nests are chunk centroids, so they get a half chunk of slack."""
    from .paths import ROOT
    out = []
    for name, slack in (("threat-nests.json", 0.0), ("explore-danger.json", CHUNK / 2)):
        try:
            d = json.loads((ROOT / "runtime" / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rows = d.get("nests", []) if isinstance(d, dict) else d
        for n in rows if isinstance(rows, list) else ():
            if isinstance(n, dict) and isinstance(n.get("x"), (int, float)) and isinstance(n.get("y"), (int, float)):
                out.append((float(n["x"]), float(n["y"]), slack))
    return out


class Clearance:
    """Every known enemy that a field plan keeps NEST_CLEAR from: spawners and worms of
    world.db, the nests of runtime/ (threat, scouts). ok(x, y) on a tile; worst(tiles)."""

    def __init__(self, con=None, extra=None):
        con = con or db()
        pts = []
        for name, x, y in con.execute("select name, x, y from entity where force = 'enemy' "
                                      "and type in ('unit-spawner', 'turret')"):
            r = WORM_RANGE.get(name)
            pts.append((x, y, NEST_CLEAR if r is None else max(NEST_CLEAR, r + WORM_MARGIN)))
        for x, y, slack in (_runtime_nests() if extra is None else extra):
            pts.append((x, y, NEST_CLEAR + slack))
        self.points = pts
        self.cell = int(max([NEST_CLEAR] + [p[2] for p in pts])) + 1
        grid = defaultdict(list)
        for x, y, r in pts:
            grid[(int(x // self.cell), int(y // self.cell))].append((x, y, r))
        self.grid = grid

    def near(self, x, y):
        """The enemy whose clearance (x, y) breaks most: (gap, (ex, ey)); gap < 0 breaks it."""
        gx, gy = int(x // self.cell), int(y // self.cell)
        best = (1e9, None)
        for a in (-1, 0, 1):
            for b in (-1, 0, 1):
                for ex, ey, r in self.grid.get((gx + a, gy + b), ()):
                    g = math.dist((x + 0.5, y + 0.5), (ex, ey)) - r
                    if g < best[0]:
                        best = (g, (ex, ey))
        return best

    def ok(self, x, y):
        return self.near(x, y)[0] >= 0

    def guard(self, p):
        """Make plan p keep clear: no tile of it (any entity) on ground ok() refuses."""
        can = p._can
        p._can = lambda x, y: can(x, y) and self.ok(x, y)
        return p

    def breaches(self, p):
        """[(item, (x, y), enemy, distance)] of p's entities standing too close."""
        out = []
        for e in p.entities:
            for c in p.footprint(e):
                g, at = self.near(*c)
                if g < 0:
                    out.append((e["item"], c, at, round(math.dist((c[0] + 0.5, c[1] + 0.5), at), 1)))
                    break
        return out


def target_header(p, plan):
    """Goals on the crude pipes of plan `plan` (its header): {tile: into}, and their centre."""
    ents = json.loads((PLANS / f"{plan}.json").read_text(encoding="utf-8"))["entities"]
    tiles = [(math.floor(e["x"]), math.floor(e["y"])) for e in ents if e["item"] == "pipe" and e.get("fluid") == "crude-oil"]
    if not tiles:
        raise SystemExit(f"{plan} has no crude-oil pipe to join")
    xs, ys = [t[0] for t in tiles], [t[1] for t in tiles]
    goals = p.network_goals("crude-oil", foreign="only", box=(min(xs), min(ys), max(xs), max(ys)))
    own = set(tiles)
    goals = {g: d for g, d in goals.items() if (g[0] + STEP[d][0], g[1] + STEP[d][1]) in own}
    return goals, (sum(xs) / len(xs), sum(ys) / len(ys)), (min(xs), min(ys), max(xs), max(ys))


def pump_sites(pts, start_box, end_box):
    """Indices of coarse points where a pump goes: each leg (with the field's pipes for the first,
    the header's for the last) spans at most LEG tiles a side."""
    sites, box = [], list(start_box)
    for i, (x, y) in enumerate(pts):
        nb = [min(box[0], x), min(box[1], y), max(box[2], x), max(box[3], y)]
        if max(nb[2] - nb[0], nb[3] - nb[1]) > LEG and i > 0:
            sites.append(i - 1)
            px, py = pts[i - 1]
            nb = [min(px, x), min(py, y), max(px, x), max(py, y)]
        box = nb
    # The last leg joins the header: its box with the header's must stay under LEG too.
    while True:
        last = pts[sites[-1]] if sites else pts[0]
        hb = [min(end_box[0], last[0]), min(end_box[1], last[1]), max(end_box[2], last[0]), max(end_box[3], last[1])]
        if max(hb[2] - hb[0], hb[3] - hb[1]) <= LEG:
            break
        k = (sites[-1] if sites else 0) + 1
        while k < len(pts) - 1:
            x, y = pts[k]
            hb = [min(end_box[0], x), min(end_box[1], y), max(end_box[2], x), max(end_box[3], y)]
            if max(hb[2] - hb[0], hb[3] - hb[1]) <= LEG:
                break
            k += 1
        sites.append(min(k, len(pts) - 1))
        break
    return sorted(set(sites))


def place_pump(p, at, d, radius=None, prefer=()):
    """A pump facing d (it moves crude toward d) on free ground near tile `at`, with its two ends
    and a pole spot free. Returns (entity index, input tile, output tile, pole tile) or None."""
    radius = radius or CHUNK // 2
    cands = sorted(((at[0] + dx, at[1] + dy) for dx in range(-radius, radius + 1) for dy in range(-radius, radius + 1)),
                   key=lambda t: abs(t[0] - at[0]) + abs(t[1] - at[1]))
    cands = [t for t in prefer if abs(t[0] - at[0]) <= 2 * radius and abs(t[1] - at[1]) <= 2 * radius] + cands
    fx, fy = STEP[d]
    for x, y in cands:
        # pump tiles: (x, y) and the one behind it; output in front of (x, y), input behind the second
        cells = [(x, y), (x - fx, y - fy)]
        out, inp = (x + fx, y + fy), (x - 2 * fx, y - 2 * fy)
        if not all(p._can(*c) for c in cells + [out, inp]):
            continue
        if not (p.can_pipe(out, "crude-oil") and p.can_pipe(inp, "crude-oil")):
            continue
        side = [(c[0] + fy * s, c[1] - fx * s) for c in cells for s in (1, -1)]
        pole = next((t for t in side if p._can(*t)), None)
        if pole is None:
            continue
        tl = (min(c[0] for c in cells), min(c[1] for c in cells))
        n = p.machine("pump", *tl, dir=d, fluid="crude-oil")
        if n is None:
            continue
        p.add("small-electric-pole", *pole)
        return n, inp, out, pole
    return None


def heading_of(a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    if abs(dx) >= abs(dy):
        return "east" if dx > 0 else "west"
    return "south" if dy > 0 else "north"


def pole_line(p, route, item="small-electric-pole", prefer=()):
    """Small poles along the tiles of `route` (in order), each as far along as the wire reaches
    from the last; poles the plan already has beside the route (at the pumps) are used.
    Returns the poles in order."""
    from .oil import PROTOS
    reach = PROTOS.entity(item)["wire"]
    side = PROTOS.entity(item)["supply"] + 1
    mine = {t for t in p.tiles if p.entities[p.tiles[t]]["item"] == item}
    # Poles that stand from the plan's last version are taken where they reach, before new ground.
    mine |= {t for t in prefer if p._can(*t)}
    offsets = sorted(((dx, dy) for dx in range(-int(side), int(side) + 1) for dy in range(-int(side), int(side) + 1)),
                     key=lambda o: abs(o[0]) + abs(o[1]))
    look = int(reach * 2)

    def spot_near(k, last):
        own = [q for q in mine if math.dist(q, route[k]) <= side and (last is None or math.dist(q, last) <= reach)]
        if own:
            return min(own, key=lambda q: math.dist(q, route[k])), True
        for dx, dy in offsets:
            c = (route[k][0] + dx, route[k][1] + dy)
            if p._can(*c) and (last is None or math.dist(c, last) <= reach):
                return c, False
        return None, False

    poles, last, i = [], None, 0
    first, had = spot_near(0, None)
    if first is None:
        p.problems.append(f"no pole spot near {route[0]}")
        return poles
    if not had:
        p.add(item, *first)
        mine.add(first)
    poles.append(first)
    last = first
    while i < len(route) - 1:
        best = own_best = None
        for k in range(i + 1, min(len(route), i + look)):
            c, had_it = spot_near(k, last)
            if c is not None and c != last:
                best = (k, c)
                if had_it:
                    own_best = (k, c)
        best = own_best or best       # a pole that is there already beats a farther new one
        if best is None:
            p.problems.append(f"no pole spot within reach of {last} along the trunk")
            return poles
        k, c = best
        if c not in mine or c not in p.tiles:
            p.add(item, *c)
            mine.add(c)
        poles.append(c)
        last, i = c, k
    return poles


def expand_route(tiles):
    """Every tile along consecutive (row or column) tiles, underground gaps filled in."""
    out = []
    for a, b in zip(tiles, tiles[1:]):
        out.append(a)
        if a[0] == b[0] or a[1] == b[1]:
            n = abs(b[0] - a[0]) + abs(b[1] - a[1])
            for k in range(1, n):
                out.append((a[0] + (b[0] - a[0]) * k // n, a[1] + (b[1] - a[1]) * k // n))
    if tiles:
        out.append(tiles[-1])
    return out


def field_plan(f, to, quiet=True):
    """The plan of field f (see fields()): pumpjacks, a crude trunk in legs with a pump between
    legs to the crude header of plan `to`, a pole line along the trunk from `to`'s poles."""
    from .oil import FluidPlan, pumpjack_field
    p = FluidPlan(f["name"], "")
    # What stands of this plan's last version is ours to lay over (Plan.ignore), its pipes too:
    # FluidPlan takes every standing pipe for a foreign one of unknown fluid.
    for t in p.ignore:
        if p.pipe.get(t, (None,))[0] == "?" and t not in p.tiles:
            del p.pipe[t]
    # Pieces of the last version that stand: the trunk keeps to them where the rules allow, so a
    # regeneration moves only what has to move.
    old = json.loads((PLANS / f"{f['name']}.json").read_text(encoding="utf-8"))["entities"] \
        if (PLANS / f"{f['name']}.json").exists() else []
    stood = [e for e in old if all(c in p.ignore for c in p.footprint(e))]
    stood_tiles = {c for e in stood for c in p.footprint(e)}
    stood_poles = [(math.floor(e["x"]), math.floor(e["y"])) for e in stood if e["item"] == "small-electric-pole"]
    stood_pumps = {}
    for e in stood:
        if e["item"] == "pump":
            w, h = p.size("pump", e.get("dir", "north"))
            tl = (math.floor(e["x"] - w / 2), math.floor(e["y"] - h / 2))
            fx, fy = STEP[e.get("dir", "north")]
            # place_pump's (x, y) is the front tile of the two
            front = tl if (fx < 0 or fy < 0) else (tl[0] + w - 1, tl[1] + h - 1)
            stood_pumps.setdefault(e.get("dir", "north"), []).append(front)
    ch = Chunks(p.world.db, own=stood_tiles)
    block, guard = nest_rules()
    clear = Clearance(p.world.db)
    clear.guard(p)                            # NEST_CLEAR from every spawner and worm, a hard rule
    goals, home, hbox = target_header(p, to)
    pts = ch.path((f["cx"], f["cy"]), home)
    if not pts:
        p.problems.append(f"{f['name']}: no route over charted ground to {to}")
        return p

    def penalty(t):
        c = (math.floor(t[0] / CHUNK), math.floor(t[1] / CHUNK))
        if c not in ch.charted:
            return 1000.0
        d = ch.nest_distance(*t)
        return (1000.0 if d < block else (2.0 * (guard - d) / guard if d < guard else 0.0)) \
            + (0.0 if t in stood_tiles else REUSE)

    x1, y1, x2, y2 = f["box"]
    sites = pump_sites(pts, (x1, y1, x2, y2), hbox)
    pumps = []
    p.phase = 0
    for k in sites:
        a = pts[k]
        b = pts[k + 1] if k + 1 < len(pts) else home
        got = place_pump(p, (int(a[0]), int(a[1])), heading_of(a, b), prefer=stood_pumps.get(heading_of(a, b), ()))
        if got is None:
            p.problems.append(f"no room for a pump near {a}")
            return p
        pumps.append(got)
    # The field: pumpjacks, their poles, the collector aimed at the first pump.
    first_goal = {pumps[0][1]: p.entities[pumps[0][0]]["dir"]} if pumps else goals
    n, total = pumpjack_field(p, (x1 - 1, y1 - 1, x2 + 1, y2 + 1), first_goal, phase_power=0, phase_pipes=1,
                              penalty=penalty, grid=False, trunk=False)
    p.phase = 1
    col = p.field_collector
    route = []
    starts = sorted(p.network_goals("crude-oil", box=(col[0] - 8, col[1] - 8, col[0] + 8, col[1] + 8)).items(),
                    key=lambda g: abs(g[0][0] - pts[min(1, len(pts) - 1)][0]) + abs(g[0][1] - pts[min(1, len(pts) - 1)][1]))
    start = starts[0] if starts else None
    legs = []
    for i in range(len(pumps) + 1):
        if i < len(pumps):
            goal = {pumps[i][1]: p.entities[pumps[i][0]]["dir"]}
        else:
            goal = goals
        if start is None:
            p.problems.append("no start for the trunk")
            return p
        laid = None
        for m in (CHUNK, 2 * CHUNK, 4 * CHUNK):      # wider when a lake or a nest is in the way
            before = len(p.problems)
            laid = p.connect(start, goal, "crude-oil", margin=m, penalty=penalty)
            if laid is not None:
                break
            del p.problems[before:]
        if laid is None:
            p.problems.append(f"no crude-oil pipe from {start[0]} to {sorted(goal)[:2]} (leg {i}) within {4 * CHUNK} tiles of the line")
            return p
        legs.append(laid)
        route += laid
        if i < len(pumps):
            n_, inp, out, pole = pumps[i]
            d = p.entities[n_]["dir"]
            route += [inp, out]
            start = (out, OPPOSITE[d])
    # Power: along the trunk from the home end (the header's plan carries power) to the field.
    p.phase = 0
    line = pole_line(p, list(reversed(expand_route(route))), prefer=stood_poles)
    from .oil import PROTOS
    reach = PROTOS.entity("small-electric-pole")["wire"]
    if line:
        own = [t for t in p.reserved if p.reserved[t] == (to, "small-electric-pole")]
        near = min(own, key=lambda t: math.dist(t, line[0]), default=None)
        if near is None or math.dist(near, line[0]) > reach:
            if near is not None:
                p.wire(near, line[0])
            else:
                grid_link(p, line[0])
        if p.field_pole and math.dist(p.field_pole, line[-1]) > reach:
            p.wire(line[-1], p.field_pole)
    # Extent of every segment (the first with the field, the last with the header).
    boxes = []
    for i, leg in enumerate(legs):
        xs = [t[0] for t in leg] + ([x1, x2] if i == 0 else []) + ([hbox[0], hbox[2]] if i == len(legs) - 1 else [])
        ys = [t[1] for t in leg] + ([y1, y2] if i == 0 else []) + ([hbox[1], hbox[3]] if i == len(legs) - 1 else [])
        boxes.append((max(xs) - min(xs) + 1, max(ys) - min(ys) + 1))
        if max(boxes[-1]) > EXTENT:
            p.problems.append(f"leg {i} spans {boxes[-1]}, over the pipeline extent {EXTENT}")
    for item, c, at, d in clear.breaches(p)[:5]:
        p.problems.append(f"{item} at {c} stands {d} tiles from the enemy at {at}, under the clearance "
                          f"{NEST_CLEAR:.0f}: clear the nest first (bin/assault)")
    am = [w[2] for w in f["wells"]]
    mp = mining_productivity(p.world.db)
    p.description = (f"Oil field {f['name']} (atlas id {f['id']}, agent/oil_fields.py): {n} pumpjacks, {total}% = "
                     f"{rate(am):.1f} crude/s now by the wells' yield, {rate(am, 0, mp):.1f} with mining productivity "
                     f"+{mp * 100:.0f}%; {rate(am, 10, mp):.1f} after 10 h, floor {rate(am, 1e6, mp):.1f}; trunk of {len(route)} pipe tiles in "
                     f"{len(legs)} legs with {len(pumps)} pumps (1,200/s each) to the crude header of {to}; "
                     f"{len(line)} poles along it from {to}; nothing within {NEST_CLEAR:.0f} tiles of a spawner or worm. Nearest nest {f['nest_dist']:.0f} tiles ({f['spawners']} spawners)"
                     + (": clear it before building (bin/assault)." if f["nest_dist"] < guard else "."))
    p.meta = {"x": {"kind": "oil-field", "field": f["name"], "to": to, "pumps": [list(q[1]) for q in pumps],
                    "legs": boxes, "crude_now": round(rate(am), 1)}}
    return p


# --- a tie between two standing crude networks ------------------------------------------------------

# name -> the two plans whose crude pipes are joined: a pipe tile of each (`start` on `a`, `end` on
# `b`) and the plan the joined crude is meant for (`to`: a pump of the joined segment must push
# toward its crude header). oil-tie-west-1 (2026-12-21): the north field of oil-block-1 is held
# behind nests, the west field stands 7 tiles from the trunk and its crude waits for space.
TIES = {"oil-tie-west-1": {"a": "oil-west", "b": "oil-f-m166-m1380", "to": "oil-block-1",
                           "start": (-248, -147), "end": (-241, -147)}}
PTG_REACH = 10              # pipe-to-ground: the partner is at most this many tiles away (game)
_DIRS = ("north", "east", "south", "west")


def pipe_segments(ents):
    """Fluid segments of plan entities as the 2.x game forms them: plain pipes join all round, a
    pipe-to-ground joins on its open side (`dir`) and to its partner underground (the nearest one
    behind it that faces the other way), a pump joins nothing: it ends a segment on each side.
    Returns (seg, boxes, pumps): seg {tile: id}, boxes {id: (x1, y1, x2, y2)}, pumps
    [{"at": (x, y), "dir": d, "in": id or None, "out": id or None}] (crude goes in -> out)."""
    kind = {}
    for e in ents:
        if e["item"] in ("pipe", "pipe-to-ground"):
            kind[(math.floor(e["x"]), math.floor(e["y"]))] = (e["item"], e.get("dir", "north"))
    parent = {t: t for t in kind}

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def opens(t, d):
        """Does the pipe on t take a plain connection on its side d?"""
        return t in kind and (kind[t][0] == "pipe" or kind[t][1] == d)

    for t, (item, d) in kind.items():
        for side in (_DIRS if item == "pipe" else (d,)):
            nb = (t[0] + STEP[side][0], t[1] + STEP[side][1])
            if opens(nb, OPPOSITE[side]):
                parent[find(t)] = find(nb)
        if item == "pipe-to-ground":
            bx, by = STEP[OPPOSITE[d]]
            for k in range(1, PTG_REACH + 1):
                nb = (t[0] + bx * k, t[1] + by * k)
                if kind.get(nb, ("",))[0] == "pipe-to-ground":
                    if kind[nb][1] == OPPOSITE[d]:
                        parent[find(t)] = find(nb)
                    break
    seg = {t: find(t) for t in kind}
    boxes = {}
    for t, i in seg.items():
        b = boxes.get(i, (t[0], t[1], t[0], t[1]))
        boxes[i] = (min(b[0], t[0]), min(b[1], t[1]), max(b[2], t[0]), max(b[3], t[1]))
    pumps = []
    for e in ents:
        if e["item"] != "pump":
            continue
        d = e.get("dir", "north")
        fx, fy = STEP[d]
        # 1 x 2: the front tile is the half toward d, the back tile the other half
        front = (math.floor(e["x"] + fx * 0.5), math.floor(e["y"] + fy * 0.5))
        back = (math.floor(e["x"] - fx * 0.5), math.floor(e["y"] - fy * 0.5))
        out, inp = (front[0] + fx, front[1] + fy), (back[0] - fx, back[1] - fy)
        pumps.append({"at": (e["x"], e["y"]), "dir": d,
                      "in": seg.get(inp) if opens(inp, d) else None,
                      "out": seg.get(out) if opens(out, OPPOSITE[d]) else None})
    return seg, boxes, pumps


def tie_facts(ents, start, end, toward=None):
    """What a tie makes of the networks of `start` and `end` (pipe tiles): {"joined", "box",
    "span": (w, h), "drains": pumps that take crude out of the joined segment, "feeds": pumps that
    push into it, "problems"}. `toward` (x, y): one draining pump must face it."""
    seg, boxes, pumps = pipe_segments(ents)
    out = {"joined": False, "box": None, "span": None, "drains": [], "feeds": [], "problems": []}
    if start not in seg or end not in seg:
        out["problems"].append(f"no pipe at {start if start not in seg else end}")
        return out
    i = seg[start]
    out["joined"] = i == seg[end]
    if not out["joined"]:
        out["problems"].append(f"the pipes at {start} and {end} are not one segment")
        return out
    b = boxes[i]
    out["box"], out["span"] = b, (b[2] - b[0] + 1, b[3] - b[1] + 1)
    if max(out["span"]) > EXTENT:
        out["problems"].append(f"the joined segment spans {out['span']}, over the pipeline extent {EXTENT}: "
                               "it would stop flowing; put a pump in the tie")
    out["drains"] = [q for q in pumps if q["in"] == i]
    out["feeds"] = [q for q in pumps if q["out"] == i]
    for q in pumps:
        if q["in"] == i and q["out"] == i:
            out["problems"].append(f"the pump at {q['at']} would pump the segment into itself")
    if toward is not None:
        def faces(q):
            dx, dy = toward[0] - q["at"][0], toward[1] - q["at"][1]
            return STEP[q["dir"]][0] * dx + STEP[q["dir"]][1] * dy > 0
        if not any(faces(q) for q in out["drains"]):
            out["problems"].append(f"no pump takes crude out of the joined segment toward {toward}: "
                                   "the tie is on the wrong side of the trunk's pump")
    return out


def _plan_ents(name):
    return json.loads((PLANS / f"{name}.json").read_text(encoding="utf-8"))["entities"]


def tie_plan(name):
    """The plan of TIES[name]: crude pipes from the pipe of plan a at `start` to the pipe of plan b
    at `end`, no pump and no pole (the segment it makes is checked against the pipeline extent
    and must have a pump that pushes toward `to`)."""
    from .oil import FluidPlan
    spec = TIES[name]
    p = FluidPlan(name, "")
    for t in p.ignore:                       # what stands of this plan's last version is ours
        if p.pipe.get(t, (None,))[0] == "?" and t not in p.tiles:
            del p.pipe[t]
    s, e = tuple(spec["start"]), tuple(spec["end"])
    for t, plan in ((s, spec["a"]), (e, spec["b"])):
        if p.reserved.get(t, (None, None))[0] != plan or p.pipe.get(t, (None, None))[1] != "pipe":
            p.problems.append(f"{plan} has no plain pipe at {t}")
    if p.problems:
        return p

    def beside(t, other):
        """Free tiles next to pipe t, nearest `other` first: [(tile, direction from it into t)]."""
        out = [((t[0] + STEP[d][0], t[1] + STEP[d][1]), OPPOSITE[d]) for d in _DIRS]
        out = [(c, into) for c, into in out if p.can_pipe(c, "crude-oil")]
        return sorted(out, key=lambda c: abs(c[0][0] - other[0]) + abs(c[0][1] - other[1]))

    starts, goals = beside(s, e), dict(beside(e, s))
    if not starts or not goals:
        p.problems.append(f"no free tile beside the pipe at {s if not starts else e}")
        return p
    laid = p.connect(starts[0], goals, "crude-oil", margin=CHUNK // 2)
    if laid is None:
        return p
    to = _plan_ents(spec["to"])
    head = [(x["x"], x["y"]) for x in to if x["item"] == "pipe" and x.get("fluid") == "crude-oil"]
    toward = (sum(h[0] for h in head) / len(head), sum(h[1] for h in head) / len(head)) if head else None
    facts = tie_facts(_plan_ents(spec["a"]) + _plan_ents(spec["b"]) + p.entities, s, e, toward)
    p.problems += facts["problems"]
    if p.problems:
        return p
    am = next(([w[2] for w in f["wells"]] for f in fields(p.world.db)
               if any(x["item"] == "pumpjack" and f["box"][0] - 2 <= x["x"] <= f["box"][2] + 2
                      and f["box"][1] - 2 <= x["y"] <= f["box"][3] + 2 for x in _plan_ents(spec["a"]))), [])
    pump = lambda q: f"({q['at'][0]:g},{q['at'][1]:g}) {q['dir']}"
    p.description = (f"Crude tie (agent/oil_fields.py TIES): {', '.join(f'{n} {k}' for k, n in sorted(p.bill().items()))} from the crude pipe of {spec['a']} at {s} "
                     f"to the trunk pipe of {spec['b']} at {e}, on the input side of the trunk's pump, so the trunk carries "
                     f"{spec['a']}'s crude ({rate(am):.1f}/s by the wells' yield, {rate(am, 10):.1f} after 10 h) to the crude header "
                     f"of {spec['to']}. One segment of {facts['span'][0]} x {facts['span'][1]} tiles (limit {EXTENT}); pumps taking "
                     f"crude out of it: {', '.join(pump(q) for q in facts['drains'])}; pumps pushing into it: "
                     f"{', '.join(pump(q) for q in facts['feeds']) or 'none'}. No pump, no power.")
    p.meta = {"x": {"kind": "oil-tie", "a": spec["a"], "b": spec["b"], "to": spec["to"], "start": list(s), "end": list(e),
                    "segment": list(facts["box"]), "span": list(facts["span"]),
                    "drains": [[q["at"][0], q["at"][1], q["dir"]] for q in facts["drains"]],
                    "feeds": [[q["at"][0], q["at"][1], q["dir"]] for q in facts["feeds"]],
                    "crude_now": round(rate(am), 1)}}
    return p


def main_tie(args):
    names = [a for a in args if not a.startswith("-")] or list(TIES)
    failed = False
    for name in names:
        if name not in TIES:
            raise SystemExit(f"no tie {name!r}: one of " + ", ".join(TIES))
        p = tie_plan(name)
        if "-q" not in args:
            print(p.draw())
        if p.problems:
            print(f"{p.name}: cannot lay this out:\n  " + "\n  ".join(p.problems))
            failed = True
            continue
        print(p.name, len(p.entities), "entities:", p.bill())
        print(p.description)
        if "--save" in args:
            print(p.save(**p.meta))
            from . import oil2
            probs = oil2.check_files([p.name], verbose=False)
        else:
            probs = own_problems(p)
        print("check:", "; ".join(probs) if probs else "ok")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":      # python3 -m agent.oil_fields tie NAME (until bin/oil passes `tie` on)
    main(sys.argv[1:])
