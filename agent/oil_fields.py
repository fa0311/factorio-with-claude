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
import heapq
import json
import math
import sys
from collections import defaultdict

from .layout import OPPOSITE, PLANS, STEP

WELL_FULL = 300000          # crude-oil normal amount: 100 % = 10 crude/s
WELL_FLOOR = 60000          # 20 %: a well never yields less than 2/s
CYCLE_TAKE = 10             # amount taken a cycle (infinite_depletion_amount)
CYCLES_PER_S = 1.0          # pumpjack mining speed 1, crude mining time 1
PUMP_RATE = 1200.0          # crude/s through one pump (game: 20 a tick)
EXTENT = 320                # default_pipeline_extent (game)
LEG = 250                   # a trunk leg's bounding box side at most: room for detours under EXTENT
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

    def __init__(self, con=None):
        con = con or db()
        self.charted = {(a, b) for a, b in con.execute("select cx, cy from charted")}
        self.water = defaultdict(int)
        for (cx, cy, n) in con.execute("select x / 32 - (x < 0 and x % 32 != 0), y / 32 - (y < 0 and y % 32 != 0), "
                                       "count(*) from water group by 1, 2"):
            self.water[(cx, cy)] = n
        self.nests = [(x, y) for x, y in con.execute(
            "select x, y from entity where force = 'enemy' and type = 'unit-spawner'")]
        grid = defaultdict(list)
        for x, y in self.nests:
            grid[(int(x // 128), int(y // 128))].append((x, y))
        self.nest_grid = grid
        self.busy = defaultdict(int)
        for (cx, cy, n) in con.execute("select cast(x / 32 as int) - (x < 0), cast(y / 32 as int) - (y < 0), count(*) "
                                       "from entity where force = 'player' group by 1, 2"):
            self.busy[(cx, cy)] = n

    def nest_distance(self, x, y):
        gx, gy = int(x // 128), int(y // 128)
        best = 1e9
        for a in (-1, 0, 1):
            for b in (-1, 0, 1):
                for n in self.nest_grid.get((gx + a, gy + b), ()):
                    best = min(best, math.dist((x, y), n))
        return best

    def cost(self, c):
        if c not in self.charted:
            return None
        x, y = c[0] * CHUNK + 16, c[1] * CHUNK + 16
        k = 1.0 + 3.0 * self.water[c] / 1024
        d = self.nest_distance(x, y)
        if d < 48:
            return None                      # through a nest: never
        if d < 128:
            k += 4.0 * (128 - d) / 80        # pumps and poles near nests get attacked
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
        if f["nest_dist"] is not None and f["nest_dist"] < 120:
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


def main(args):
    if args[0] == "fields":
        return main_fields(args[1:])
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
