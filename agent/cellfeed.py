"""Feeds of the v2 science cells: drills, furnace blocks and trunks to a cell's gates (docs/scale.md).

  bin/cellfeed                  the feed plans, what each delivers, and what is still missing per gate
  bin/cellfeed gen [NAME] [-q]  generate plans/v2-feed-*.json (all, or one) and check them
  bin/cellfeed check            lanes (furnaces per output lane), nests, bin/oil check of the saved feeds
  bin/cellfeed budget           entities, iron, copper, kW and build minutes of each feed plan

A cell takes plates at its gates (bin/scale gates): north-facing belt tiles in a row at the
cell's south edge. Every feed here ends in a fast splitter two rows south of a pair of gates of
the same item, so one trunk serves both gates (a and b) and each plan delivers on its own.

Rules every feed keeps (checked by `check`, tested in tests/test_cellfeed.py):
  - furnaces per output lane <= lane rate / furnace rate (fast lane 900/min: 24 steel or electric
    furnaces of iron or copper plate). A furnace block puts each furnace row on its own lane.
  - nothing within NEST_CLEAR tiles of a nest (runtime/threat-nests.json and every spawner or
    worm in runtime/world.db).
  - only the best researched tiers: fast belts, fast inserters, medium poles, electric furnaces
    (no coal: there is no free coal within 300 tiles of the south cells).

Nothing here talks to the game: world.db, plans/ and config/ only.
"""
import json
import math
import sys

from .layout import PLANS, STEP, Plan
from .paths import ROOT

NEST_CLEAR = 64
BELT, UG, SPLITTER = "fast-transport-belt", "fast-underground-belt", "fast-splitter"
INSERTER, POLE = "fast-inserter", "medium-electric-pole"
FURNACE = "electric-furnace"
LANE = 900                       # fast belt, one lane, items/min
FURNACE_RATE = 37.5              # iron or copper plate a minute of an electric (or steel) furnace
STEEL_RATE = 7.5                 # steel a minute of one (5 plates in)
DRILL_MIN_ORE = 10               # a drill stands only where its 5x5 has this many free ore tiles
WIRE = 7                         # pole hops: the shorter reach of a medium and a small pole
BUILD_RATE = 190                 # entities a minute the builders place (operator's figure)

CELL = "v2-cell-1a"


def gates(cell=CELL):
    """{key: (x, y, item, per_min)} of a saved cell."""
    x = json.loads((PLANS / f"{cell}.json").read_text(encoding="utf-8"))["x"]
    return {k: (g["at"][0], g["at"][1], g["item"], g["per_min"]) for k, g in x["gates"].items()}


def nests():
    """Every known nest: runtime/threat-nests.json and the spawners and worms of world.db."""
    from .world import connect
    out = []
    path = ROOT / "runtime" / "threat-nests.json"
    if path.exists():
        out += [(n["x"], n["y"]) for n in json.loads(path.read_text(encoding="utf-8"))]
    db = connect()
    out += [(x, y) for x, y in db.execute("select x, y from entity where force = 'enemy' and type in ('unit-spawner', 'turret')")]
    return out


def near_nest(t, ns):
    return any(math.dist(t, n) < NEST_CLEAR for n in ns)


def nest_tiles(box, ns):
    x1, y1, x2, y2 = box
    out = set()
    for nx, ny in ns:
        if nx + NEST_CLEAR < x1 or nx - NEST_CLEAR > x2 or ny + NEST_CLEAR < y1 or ny - NEST_CLEAR > y2:
            continue
        for x in range(max(x1, math.floor(nx - NEST_CLEAR)), min(x2, math.ceil(nx + NEST_CLEAR)) + 1):
            for y in range(max(y1, math.floor(ny - NEST_CLEAR)), min(y2, math.ceil(ny + NEST_CLEAR)) + 1):
                if math.dist((x, y), (nx, ny)) < NEST_CLEAR:
                    out.add((x, y))
    return out


def route(p, a, b, last=None, ns=()):
    """Plan.route kept off the nests; the belts it lays become fast belts (tiered())."""
    box = (min(a[0], b[0]) - 41, min(a[1], b[1]) - 41, max(a[0], b[0]) + 41, max(a[1], b[1]) + 41)
    p.route(a, b, last=last, avoid=nest_tiles(box, ns))


def tiered(p):
    """Yellow belt pieces laid by Plan.route / Plan.belt become fast ones (the route search keeps
    undergrounds within 4 tiles, inside a fast underground's reach)."""
    swap = {"transport-belt": BELT, "underground-belt": UG, "splitter": SPLITTER}
    for e in p.entities:
        e["item"] = swap.get(e["item"], e["item"])
    # A pole Plan.wire shares with another plan (or one that stands) keeps that plan's name:
    # two names on one tile are an overlap to bin/oil check. The tiers are chosen here, so
    # save() does not rename anything (Plan.tiers).
    for t, i in p.tiles.items():
        e = p.entities[i]
        if "electric-pole" in e["item"]:
            other = p.world.solid.get(t) or p.reserved.get(t, ("", ""))[1]
            if other and "electric-pole" in other:
                e["item"] = other
    p.tiers = False


# ---------------------------------------------------------------- pieces

def drill_strip(p, ore, bx, y1, y2, taken, min_ore=DRILL_MIN_ORE):
    """Drills on both sides of a north-flowing belt on column bx, rows y1..y2: units of seven
    rows (drill, pole row, drill) so one medium pole beside the belt powers the four drills
    around it. A drill stands only where at least min_ore tiles of its 5x5 hold `ore` that no
    other drill mines (`taken`) and no other ore. Returns (drills, top belt tile, ore tiles)."""
    world, placed, mined, rows = p.world, 0, set(), []
    for uy in range(y1, y2 - 2, 7):
        got = False
        for dy in (0, 4):
            y = uy + dy
            for x, facing in ((bx - 3, "east"), (bx + 1, "west")):
                area = [(x + i, y + j) for i in range(-1, 4) for j in range(-1, 4)]
                names = [world.ore.get(t, ("",))[0] for t in area]
                if any(n and n != ore for n in names):
                    continue
                free = [t for t in area if world.ore.get(t, ("",))[0] == ore and t not in taken and t not in mined]
                if len(free) >= min_ore and p.add("electric-mining-drill", x, y, optional=True, dir=facing):
                    placed += 1
                    got = True
                    mined.update(free)
        if got:
            rows.append(uy)
            p.add(POLE, bx - 1, uy + 3, optional=True) or p.add(POLE, bx + 1, uy + 3, optional=True)
    if not rows:
        return 0, None, set()
    top, bottom = min(rows), max(rows) + 6
    p.belt([(bx, bottom), (bx, top)], item=BELT, last="north")
    return placed, (bx, top), mined


def taken_ore(p):
    """Ore tiles some drill of another plan (or standing) already mines."""
    out = set()
    for t, (_, item) in p.reserved.items():
        if item == "electric-mining-drill":
            out.update((t[0] + dx, t[1] + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1))
    for t, name in p.world.solid.items():
        if name in ("electric-mining-drill", "burner-mining-drill"):
            out.update((t[0] + dx, t[1] + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1))
    return out


def furnace_block(p, x0, y0, n, out="west"):
    """Two rows of n electric furnaces around one ore belt. Rows from the top (y0):

        y0      plate belt A (row 1's plates, its far = north lane)
        y0+1    fast inserters out, medium poles
        y0+2..4 furnaces, row 1
        y0+5    fast inserters in, medium poles
        y0+6    ore belt (enters at the far end from `out`)
        y0+7    fast inserters in
        y0+8..10 furnaces, row 2
        y0+11   fast inserters out, medium poles
        y0+12   plate belt B (row 2's plates, its far = south lane)

    At the `out` end belt A turns down and side-loads B's empty lane: the plates leave on one
    belt with one row per lane (n <= 24 for a fast belt). Returns ports and the box."""
    W = 3 * n
    X = (lambda x: x) if out == "west" else (lambda x: 2 * x0 + W - 1 - x)
    back = out
    fwd = "east" if out == "west" else "west"
    for i in range(n):
        sx, cx = x0 + 3 * i, x0 + 3 * i + 1
        p.add(FURNACE, min(X(sx), X(sx + 2)), y0 + 2)
        p.add(FURNACE, min(X(sx), X(sx + 2)), y0 + 8)
        p.add(INSERTER, X(cx), y0 + 1, drop="north")
        p.add(INSERTER, X(cx), y0 + 5, drop="north")
        p.add(INSERTER, X(cx), y0 + 7, drop="south")
        p.add(INSERTER, X(cx), y0 + 11, drop="south")
        if i % 2 == 0:
            for y in (y0 + 1, y0 + 5, y0 + 11):
                p.add(POLE, X(sx), y)
    a, b = X(x0), X(x0 + W - 1)
    step = STEP[back][0]
    ex = a + step                                   # the column outside the `out` end
    # ore flows towards the out end and stops: its last tile turns north, so nothing runs on
    # into belt A's column beyond the out end
    p.belt([(b, y0 + 6), (a, y0 + 6)], item=BELT, last="north")
    p.belt([(b, y0), (ex, y0), (ex, y0 + 11)], item=BELT, last="south")
    p.belt([(b, y0 + 12), (ex, y0 + 12)], item=BELT, last=back)
    return {"ore_in": (b - step, y0 + 6), "ore_dir": back, "plates_out": (ex + step, y0 + 12), "plates_dir": back,
            "pole": (X(x0), y0 + 5), "box": (min(a, b) - 1, y0, max(a, b) + 2, y0 + 13), "furnaces": 2 * n, "n": n}


def gate_pair(p, ga, gb, sy):
    """A fast splitter facing north whose left output runs north into gate a and right output
    into gate b (gb = ga + 3, same row). The splitter's top-left tile is (ga, sy); it is fed
    from the south at (ga, sy + 1). Returns the inlet tile."""
    (ax, ay), (bx_, by) = ga, gb
    p.add(SPLITTER, ax, sy, dir="north")
    p.belt([(ax, sy - 1), (ax, ay + 1)], item=BELT, last="north")
    p.belt([(ax + 1, sy - 1), (ax + 1, sy - 2), (bx_, sy - 2), (bx_, by + 1)], item=BELT, last="north")
    return (ax, sy + 1)


def keep_clear(p, cell, inlet):
    """Tiles a trunk may not use: the cell's own box (its south rows) and the gates' feed rows
    (from the gate row down to one row below the splitters' inlets) across every gate, but for
    `inlet` and the tile below it: each trunk comes up from the south into its own splitter,
    so the other gates' approach columns stay open."""
    x = json.loads((PLANS / f"{cell}.json").read_text(encoding="utf-8"))["x"]
    bx1, by1, bx2, by2 = x["box"]
    xs = [g["at"][0] for g in x["gates"].values()]
    gy = x["gate_y"]
    held = {(i, j) for i in range(bx1, bx2) for j in range(max(by1, by2 - 30), by2)}
    held |= {(i, j) for i in range(min(xs) - 1, max(xs) + 2) for j in range(gy + 1, inlet[1] + 2)}
    held -= set(p.tiles)
    held -= {tuple(inlet), (inlet[0], inlet[1] + 1)}
    p.held |= held


def nearest_pole(p, at, radius=120):
    """Nearest standing pole of ours (a powered network is assumed for a standing pole)."""
    best = None
    for t, name in p.world.solid.items():
        if name in ("small-electric-pole", "medium-electric-pole", "big-electric-pole", "substation"):
            d = math.dist(t, at)
            if d <= radius and (best is None or d < best[0]):
                best = (d, t)
    return best[1] if best else None


def power(p, at):
    """Medium poles from tile `at` (a pole of this plan) to the nearest standing pole."""
    to = nearest_pole(p, at)
    if to is None:
        p.problems.append(f"no standing pole within 120 tiles of {at}")
        return None
    p.wire(at, to, reach=WIRE, item=POLE)
    return to


def free_box(p, box):
    x1, y1, x2, y2 = box
    return all(p._can(x, y) for x in range(x1, x2) for y in range(y1, y2))


def find_block_site(p, n, area, ns, out="west"):
    """Top-left (x0, y0) of the first free furnace block in `area` (x1, y1, x2, y2), scanning
    from the area's north-west, with one free tile all round."""
    x1, y1, x2, y2 = area
    W, H = 3 * n + 4, 15
    for y in range(y1, y2 - H):
        for x in range(x1, x2 - W):
            if free_box(p, (x, y, x + W, y + H)) and not near_nest((x + W / 2, y + H / 2), ns):
                return x + 2, y + 1
    return None


# ---------------------------------------------------------------- the feed plans

def feed_copper_1(cell=CELL):
    """Copper from the free edges of copper patch 11 (x-copper-01 mines its middle): two strips
    of drills, one ore trunk to an electric furnace block south of the gates, the plates to
    the copper gates a and b through a fast splitter."""
    G = gates(cell)
    ns = nests()
    p = Plan("v2-feed-copper-1", "")
    taken = taken_ore(p)
    # strips beside x-copper-01's (x 207..223): belt columns 203 and 227 (drills x 200..206, 224..230)
    n1, top1, m1 = drill_strip(p, "copper-ore", 203, 171, 206, taken)
    n2, top2, m2 = drill_strip(p, "copper-ore", 227, 171, 206, taken | m1)
    drills = n1 + n2
    g = _game()
    ore = sum(min(LANE * 2, k * g.drill("copper-ore")) for k in (n1, n2))
    n = max(1, math.ceil(ore / FURNACE_RATE / 2))
    if n > LANE / FURNACE_RATE:
        p.problems.append(f"{n} furnaces a row exceed a fast lane")
    ga, gb = G["copper-plate@a"], G["copper-plate@b"]
    inlet = gate_pair(p, ga[:2], gb[:2], ga[1] + 7)
    keep_clear(p, cell, inlet)
    site = find_block_site(p, n, (40, ga[1] + 9, 112, ga[1] + 60), ns, out="east")
    if site is None:
        p.problems.append("no free ground for the furnace block south of the gates")
        return p, {}
    blk = furnace_block(p, *site, n, out="east")
    # ore: the east strip side-loads the west strip's trunk just north of the patch, the trunk
    # runs to the block's ore inlet
    if top2:     # side-loads the west strip's belt from the east, in its top unit's pole row
        route(p, (top2[0], top2[1] - 1), (top1[0] + 1, top1[1] + 3), last="west", ns=ns)
    route(p, (top1[0], top1[1] - 1), blk["ore_in"], last=blk["ore_dir"], ns=ns)
    route(p, blk["plates_out"], inlet, last="north", ns=ns)
    power(p, blk["pole"])
    # drill strips: their pole columns to the grid
    for top in (top1, top2):
        if top:
            poles = [t for t, i in p.tiles.items() if p.entities[i]["item"] == POLE and abs(t[0] - top[0]) <= 1 and t[1] >= top[1]]
            if poles:
                power(p, min(poles, key=lambda t: t[1]))
    tiered(p)
    rate = min(ore, 2 * n * FURNACE_RATE)
    info = {"kind": "feed", "cell": cell, "item": "copper-plate", "gates": ["copper-plate@a", "copper-plate@b"],
            "drills": drills, "ore_per_min": round(ore), "furnaces": 2 * n, "per_lane": n,
            "gives": {"copper-plate": round(rate)}, "block": list(blk["box"])}
    p.description = (f"Copper for {cell}: {drills} electric drills on the free west and east edges of copper patch 11 "
                     f"(x-copper-01 mines its middle), {round(ore)} ore/min by one fast belt to {2 * n} electric furnaces "
                     f"in two rows of {n} (one row per lane) at {site}, {round(rate)} copper-plate/min through a fast splitter "
                     f"into gates a {ga[:2]} and b {gb[:2]}. agent/cellfeed.py")
    return p, info


def feed_iron_1(cell=CELL):
    """Iron: x-iron-01's plate belt goes on past its 16 builder chests (they keep first pick)
    from (184,278) west to the iron gates a and b through a fast splitter. Up to 330/min."""
    G = gates(cell)
    ns = nests()
    p = Plan("v2-feed-iron-1", "")
    x = json.loads((PLANS / "x-iron-01.json").read_text(encoding="utf-8"))["x"]
    start = tuple(x["plates_next"])
    ga, gb = G["iron-plate@a"], G["iron-plate@b"]
    inlet = gate_pair(p, ga[:2], gb[:2], ga[1] + 7)
    keep_clear(p, cell, inlet)
    route(p, start, inlet, last="north", ns=ns)
    tiered(p)
    rate = x["gives"]["iron-plate"]
    info = {"kind": "feed", "cell": cell, "item": "iron-plate", "gates": ["iron-plate@a", "iron-plate@b"],
            "from": "x-iron-01", "gives": {"iron-plate": rate}, "start": list(start)}
    p.description = (f"Iron for {cell}: x-iron-01's plate belt on past its builder chests (they fill first) from {start} "
                     f"to a fast splitter into iron gates a {ga[:2]} and b {gb[:2]}: up to {rate} iron-plate/min "
                     "once the builders' chests are full. agent/cellfeed.py")
    return p, info


FEEDS = {"v2-feed-iron-1": feed_iron_1, "v2-feed-copper-1": feed_copper_1}


def _game():
    from .expand import Game
    return Game()


# ---------------------------------------------------------------- checks

def lane_loads(entities):
    """[(belt tile, lane, furnaces, per_min)] of every belt lane furnaces' output inserters load,
    followed inside the plan to where the run ends (the 3x3 electric furnace included)."""
    belts, furn = {}, {}
    from .layout import SIZE
    for e in entities:
        it = e["item"]
        if "belt" in it and "underground" not in it or "underground" in it:
            belts[(math.floor(e["x"]), math.floor(e["y"]))] = (e.get("dir", "north"), e.get("ug"), it)
        elif it in ("stone-furnace", "steel-furnace", "electric-furnace"):
            w = SIZE[it][0]
            x0, y0 = round(e["x"] - w / 2), round(e["y"] - w / 2)
            for i in range(w):
                for j in range(w):
                    furn[(x0 + i, y0 + j)] = it
    left = {"north": "west", "south": "east", "east": "north", "west": "south"}
    load = {}
    for e in entities:
        if "inserter" not in e["item"] or "drop" not in e:
            continue
        ix, iy = math.floor(e["x"]), math.floor(e["y"])
        dx, dy = STEP[e["drop"]]
        r = 2 if e["item"] == "long-handed-inserter" else 1
        src, dst = (ix - dx * r, iy - dy * r), (ix + dx * r, iy + dy * r)
        if src not in furn or dst not in belts:
            continue
        d = belts[dst][0]
        if e["drop"] not in (left[d], {"north": "south", "south": "north", "east": "west", "west": "east"}[left[d]]):
            continue
        lane = "left" if left[d] == e["drop"] else "right"
        t, seen = dst, set()
        while t in belts and t not in seen:
            seen.add(t)
            d, ug, _ = belts[t]
            sx, sy = STEP[d]
            nxt = (t[0] + sx, t[1] + sy)
            if ug == "input":
                for k in range(1, 12):
                    c = (t[0] + sx * k, t[1] + sy * k)
                    if c in belts and belts[c][1] == "output":
                        nxt = c
                        break
            if nxt not in belts:
                break
            nd = belts[nxt][0]
            if nd != d and belts[nxt][1] is None:
                bx, by = STEP[nd]
                behind = (nxt[0] - bx, nxt[1] - by)
                if behind in belts and belts[behind][0] == nd and behind != t:
                    break                 # side-load onto another run: counted there by its own lane
            t = nxt
        n, rate = load.get((t, lane), (0, 0.0))
        load[(t, lane)] = (n + 1, rate + FURNACE_RATE)
    return [(t, lane, n, rate) for (t, lane), (n, rate) in sorted(load.items())]


LANE_CAP = {"transport-belt": 450, "fast-transport-belt": 900, "express-transport-belt": 1350}


def lane_problems(name, entities):
    out = []
    belts = {(math.floor(e["x"]), math.floor(e["y"])): e["item"] for e in entities if "belt" in e["item"]}
    for t, lane, n, rate in lane_loads(entities):
        cap = LANE_CAP.get(belts.get(t, "").replace("underground-belt", "transport-belt"), 450)
        if rate > cap:
            out.append(f"{name}: {n} furnaces put {rate:g}/min on the {lane} lane ending at {t} (carries {cap})")
    return out


def nest_problems(name, entities, ns=None):
    ns = nests() if ns is None else ns
    bad = [e for e in entities if near_nest((e["x"], e["y"]), ns)]
    return [f"{name}: {len(bad)} entities within {NEST_CLEAR} tiles of a nest (first {bad[0]['item']} at ({bad[0]['x']},{bad[0]['y']}))"] if bad else []


def saved():
    return sorted(p.stem for p in PLANS.glob("v2-feed-*.json"))


def check(names=None):
    from . import oil
    names = names or saved()
    ns = nests()
    problems = []
    for n in names:
        ents = json.loads((PLANS / f"{n}.json").read_text(encoding="utf-8"))["entities"]
        problems += lane_problems(n, ents) + nest_problems(n, ents, ns)
    for line in problems:
        print("  " + line)
    problems += list(oil.check(names) or [])
    return problems


def budget(names=None):
    from .expand import cost
    g = _game()
    rows = []
    for n in names or saved():
        d = json.loads((PLANS / f"{n}.json").read_text(encoding="utf-8"))
        c = cost(g, d["entities"])
        rows.append((n, c, d.get("x", {}).get("gives", {})))
    return rows


def generate(names=None, quiet=False):
    out = []
    for name in names or list(FEEDS):
        p, info = FEEDS[name]()
        if p.problems:
            raise SystemExit(f"{name}: cannot lay this out:\n  " + "\n  ".join(p.problems))
        from .expand import cost
        info.update(cost(_game(), p))
        if not quiet:
            print(p.draw())
        p.save(x=info)
        print(f"{name}: {len(p.entities)} entities, {info.get('gives')}, iron {info['iron']}, kW {info['kw']}")
        out.append(name)
    return out


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print(__doc__)
        for n, c, gives in budget():
            print(f"  {n:20} {c['entities']:5} entities  iron {c['iron']:6}  copper {c['copper']:5}  {c['kw']:6} kW  "
                  f"{c['entities'] / BUILD_RATE:5.1f} min  gives {gives}")
        return
    if args[0] == "gen":
        names = [a for a in args[1:] if not a.startswith("-")] or None
        done = generate(names, quiet="-q" in args)
        sys.exit(1 if check(done) else 0)
    if args[0] == "check":
        sys.exit(1 if check() else 0)
    if args[0] == "budget":
        tot = {"entities": 0, "iron": 0, "copper": 0, "kw": 0}
        for n, c, gives in budget():
            for k in tot:
                tot[k] += c[k]
            print(f"{n:20} {c['entities']:5} entities  iron {c['iron']:6}  copper {c['copper']:5}  {c['kw']:6} kW  "
                  f"{c['entities'] / BUILD_RATE:5.1f} min at {BUILD_RATE}/min  gives {gives}")
        print(f"{'total':20} {tot['entities']:5} entities  iron {tot['iron']:6}  copper {tot['copper']:5}  {tot['kw']:6} kW  "
              f"{tot['entities'] / BUILD_RATE:5.1f} min")
        return
    raise SystemExit(__doc__)
