"""Feeds of the v2 science cells: drills, furnace blocks and trunks to a cell's gates (docs/scale.md).

  bin/cellfeed                  the feed plans, what each delivers, and what is still missing per gate
  bin/cellfeed gen [NAME] [-q]  generate plans/v2-feed-*.json (all, or one) and check them
  bin/cellfeed check            lanes (furnaces per output lane), nests, bin/oil check of the saved feeds,
                                and the cell's balance (an item no feed covers is reported, not an error)
  bin/cellfeed budget           entities, iron, copper, kW and build minutes of each feed plan

A cell takes plates at its gates (bin/scale gates): north-facing belt tiles in a row at the
cell's south edge. Iron and copper end in a splitter SPLIT_ROW rows south of a pair of gates of
the same item (one trunk serves gates a and b; the first plan of an item owns the splitter, the
next joins its second input). Plastic and sulfur come from the north refinery block by a tap
splitter on the source plan's belt (its owner places it) and join oil-block-0's gate lines.

Rules every feed keeps (checked by `check`, tested in tests/test_cellfeed.py):
  - furnaces per output lane <= lane rate / furnace rate (fast lane 900/min: 24 steel or electric
    furnaces of iron or copper plate). A furnace block puts each furnace row on its own lane.
  - nothing within NEST_CLEAR tiles of a nest (runtime/threat-nests.json and every spawner or
    worm in runtime/world.db).
  - tiers by need (tiered()): fast only where a lane carries over 450/min; electric furnaces
    (no coal: there is no free coal within 300 tiles of the south cells).
  - trunks keep off tiles another belt, splitter or inserter feeds (fed_tiles), and long ones run
    in legs through corridors chosen by hand (route_legs).
  - regenerating keeps what stands: own ghosts are adopted (feed_plan), a built pole line stays
    (standing_line).

Nothing here talks to the game: world.db, plans/ and config/ only.
"""
import json
import math
import sys

from .layout import PLANS, STEP, Plan
from .paths import ROOT

NEST_CLEAR = 64
# Tier by need (operator, 2026-12-20): pieces are laid in the base tier and tiered() raises
# them only where the flow asks for it; poles are medium (in a furnace block and on a line
# they save poles over small ones: supply 7x7 against 5x5).
BELT, UG, SPLITTER = "transport-belt", "underground-belt", "splitter"
INSERTER, POLE = "inserter", "medium-electric-pole"
YELLOW_LANE = 450                # items a minute on one lane of a yellow belt
INSERTER_MARGIN = 0.8            # a plain inserter is enough while it is busy at most this share
FURNACE = "electric-furnace"
LANE = 900                       # fast belt, one lane, items/min: the most any feed lane may carry
FURNACE_RATE = 37.5              # iron or copper plate a minute of an electric (or steel) furnace
STEEL_RATE = 7.5                 # steel a minute of one (5 plates in)
DRILL_MIN_ORE = 10               # a drill stands only where its 5x5 has this many free ore tiles
WIRE = 7                         # pole hops: the shorter reach of a medium and a small pole
BUILD_RATE = 190                 # entities a minute the builders place (operator's figure)

CELL = "v2-cell-1a"


def gates(cell=CELL):
    """{key: (x, y, item, per_min)} of a saved cell. A science2 cell names its gate's items in
    `items` ({item: per_min}); a gate of two items (battery|steel-plate) gets them joined by |."""
    x = json.loads((PLANS / f"{cell}.json").read_text(encoding="utf-8"))["x"]
    return {k: (g["at"][0], g["at"][1], g.get("item") or "|".join(g["items"]), g["per_min"]) for k, g in x["gates"].items()}


def gate_items(cell=CELL):
    """[(key, item, per_min)]: every item a gate of `cell` takes (one row per item of a mixed gate)."""
    out = []
    for k, (_, _, item, rate) in gates(cell).items():
        if "|" not in item:
            out.append((k, item, rate))
            continue
        g = json.loads((PLANS / f"{cell}.json").read_text(encoding="utf-8"))["x"]["gates"][k]
        out += [(k, i, r) for i, r in g["items"].items()]
    return out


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


STEPS = {"north": (0, -1), "south": (0, 1), "east": (1, 0), "west": (-1, 0)}
INSERTERS = ("inserter", "fast-inserter", "long-handed-inserter", "bulk-inserter", "burner-inserter")
DIR16 = {0: "north", 4: "east", 8: "south", 12: "west"}


def fed_tiles(p, box):
    """Tiles a trunk must keep off because something else puts items there: the tile in front of
    another plan's or a standing belt, splitter or underground (a side-load onto the trunk), and
    the tiles around an inserter (it may drop on or take from the trunk). Standing entities no
    plan owns count too: an orphan belt once side-loaded ammunition onto a sulfur trunk."""
    from .world import connect
    x1, y1, x2, y2 = box
    out = set()
    for (x, y), (d, ug) in p.reserved_dir.items():
        if x1 <= x <= x2 and y1 <= y <= y2 and ug != "input":
            out.add((x + STEPS[d][0], y + STEPS[d][1]))
    for (x, y), (_, item) in p.reserved.items():
        if item in INSERTERS and x1 <= x <= x2 and y1 <= y <= y2:
            out |= {(x + dx, y + dy) for dx, dy in STEPS.values()}
    rows = connect().execute(
        "select name, type, x, y, dir from entity where force = 'player' and x between ? and ? and y between ? and ? "
        "and type in ('transport-belt', 'underground-belt', 'splitter', 'inserter')", (x1, x2, y1, y2))
    own = PLANS / f"{p.name}.json"
    mine = {c for e in json.loads(own.read_text(encoding="utf-8"))["entities"] for c in p.footprint(e)} if own.exists() else set()
    for name, kind, x, y, d in rows:
        t = (math.floor(x), math.floor(y))
        if t in p.reserved or t in mine:     # a plan's piece: its plan entry above, or this plan's own
            continue
        if kind == "inserter":
            out |= {(t[0] + dx, t[1] + dy) for dx, dy in STEPS.values()}
            continue
        dx, dy = STEPS[DIR16.get(d, "north")]
        if kind == "splitter":          # two tiles across its heading
            sx, sy = (abs(dy), abs(dx))
            ends = [(math.floor(x - sx / 2), math.floor(y - sy / 2)), (math.floor(x + sx / 2), math.floor(y + sy / 2))]
        else:
            ends = [t]
        out |= {(ex + dx, ey + dy) for ex, ey in ends}
    return out


def feed_plan(name):
    """A Plan that takes its own last version as built, ghosts included: Plan.ignore adopts our
    standing pieces by family, but robots build from ghosts ("entity-ghost" in world.db), and
    those would otherwise block the plan they belong to."""
    p = Plan(name, "")
    # another plan's ghost (a piece the enemy destroyed, the director rebuilds it) counts as that
    # plan's piece: a pole of it is shared as if it stood (v2-purple-1's pole at (-38.5,229.5))
    for t, n in list(p.world.solid.items()):
        if n == "entity-ghost" and t in p.reserved and p.reserved[t][0] != name:
            p.world.solid[t] = p.reserved[t][1]
    mine = PLANS / f"{name}.json"
    if mine.exists():
        for e in json.loads(mine.read_text(encoding="utf-8"))["entities"]:
            cells = p.footprint(e)
            if all(p.world.solid.get(c) in ("entity-ghost", None) or c in p.ignore for c in cells):
                p.ignore.update(c for c in cells if p.world.solid.get(c) == "entity-ghost")
    return p


CLIFF_MARGIN = 1     # tiles round a cliff's stored box: world.db keeps an axis-aligned box of the cliff's
                     # rotated collision, and the game refused belts one tile outside it (570.5,-113.5, 2026-12-20)


def cliff_tiles(box, margin=CLIFF_MARGIN):
    """Tiles within `margin` of a cliff's box (world.db) inside `box`."""
    from .world import connect
    x1, y1, x2, y2 = box
    out = set()
    rows = connect().execute("select x1, y1, x2, y2 from entity where type = 'cliff' and x2 >= ? and x1 <= ? "
                             "and y2 >= ? and y1 <= ?", (x1 - margin, x2 + margin, y1 - margin, y2 + margin))
    for a, b, c, d in rows:
        for x in range(math.floor(a) - margin, math.ceil(c) + margin):
            for y in range(math.floor(b) - margin, math.ceil(d) + margin):
                out.add((x, y))
    return out


def route(p, a, b, last=None, ns=(), avoid=()):
    """Plan.route kept off the nests, off tiles something else feeds (fed_tiles), off cliffs with
    a margin (cliff_tiles) and `avoid`; tiered() decides the belt tier later."""
    box = (min(a[0], b[0]) - 41, min(a[1], b[1]) - 41, max(a[0], b[0]) + 41, max(a[1], b[1]) + 41)
    keep_off = (nest_tiles(box, ns) | fed_tiles(p, box) | cliff_tiles(box) | set(avoid)) - {tuple(a), tuple(b)}
    p.route(a, b, last=last, avoid=keep_off)


def tiered(p, lane, swing):
    """Raise the plan's pieces where its flows need it: belts, undergrounds and splitters become
    fast when its busiest lane carries more than a yellow lane (`lane`, items/min), inserters
    fast when one must move more than a plain one does at INSERTER_MARGIN (`swing`, items/min).
    The route search keeps undergrounds within 4 tiles: inside either tier's reach."""
    fast_belts = lane > YELLOW_LANE + 1e-6
    fast_ins = swing > 0 and swing > INSERTER_MARGIN * _game().inserter("inserter")
    swap = {}
    if fast_belts:
        swap.update({"transport-belt": "fast-transport-belt", "underground-belt": "fast-underground-belt",
                     "splitter": "fast-splitter"})
    if fast_ins:
        swap["inserter"] = "fast-inserter"
    from .layout import rank, same_family
    for e in p.entities:
        e["item"] = swap.get(e["item"], e["item"])
        stood = p.standing_at(e)        # a better piece of the same family that stands stays
        if stood and stood != e["item"] and same_family(stood, e["item"]) and rank(stood) > rank(e["item"]):
            e["item"] = stood
    p.tiering = {"lane": round(lane, 1), "belt": "fast" if fast_belts else "yellow", "swing": round(swing, 1),
                 "inserter": "fast-inserter" if fast_ins else "inserter"}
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
    sides = {"east": 0, "west": 0}            # drills by facing: each side loads its own lane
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
                    sides[facing] += 1
                    got = True
                    mined.update(free)
        if got:
            rows.append(uy)
            p.add(POLE, bx - 1, uy + 3, optional=True) or p.add(POLE, bx + 1, uy + 3, optional=True)
    p.strip_sides = getattr(p, "strip_sides", []) + [sides]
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
        if name in ("electric-mining-drill", "burner-mining-drill") and t not in p.ignore:   # not our own
            out.update((t[0] + dx, t[1] + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1))
    return out


BLOCK_ROWS = 16                  # rows of a furnace block
WALK = (7, 8)                    # its walkway rows: a builder stands there within reach of every piece


def furnace_block(p, x0, y0, n, out="west"):
    """Two rows of n electric furnaces with a two-row walkway between them. Rows from the top:

        y0       plate belt A (row 1's plates, on its north lane)
        y0+1     inserters out (drop north), medium poles
        y0+2..4  furnaces, row 1
        y0+5     inserters in, medium poles
        y0+6     ore belt 1
        y0+7..8  walkway (only the ore link at the far end crosses it)
        y0+9     ore belt 2
        y0+10    inserters in, medium poles
        y0+11..13 furnaces, row 2
        y0+14    inserters out (drop south), medium poles
        y0+15    plate belt B (row 2's plates, on its south lane)

    Ore enters at the far end from `out` into a splitter (column fc, rows 6-7): one output is
    ore belt 1, the other runs down the walkway's end into ore belt 2. Both ore belts stop at
    the out end (their last tiles turn away). At the out end belt A turns down and side-loads
    B's empty north lane: the plates leave on one belt, one row per lane. Every piece is within
    7.5 tiles of a standing spot two rows wide (agent/build.py: REACH 7.5, CLEARANCE 1)."""
    W = 3 * n
    X = (lambda x: x) if out == "west" else (lambda x: 2 * x0 + W - 1 - x)
    back = out
    for i in range(n):
        sx, cx = x0 + 3 * i, x0 + 3 * i + 1
        p.add(FURNACE, min(X(sx), X(sx + 2)), y0 + 2)
        p.add(FURNACE, min(X(sx), X(sx + 2)), y0 + 11)
        p.add(INSERTER, X(cx), y0 + 1, drop="north")
        p.add(INSERTER, X(cx), y0 + 5, drop="north")
        p.add(INSERTER, X(cx), y0 + 10, drop="south")
        p.add(INSERTER, X(cx), y0 + 14, drop="south")
        if i % 2 == 0:
            for y in (y0 + 1, y0 + 5, y0 + 10, y0 + 14):
                p.add(POLE, X(sx), y)
    if n % 2 == 0:                                  # the last furnace is odd: poles past the far end
        for y in (y0 + 1, y0 + 5, y0 + 10, y0 + 14):
            p.add(POLE, X(x0 + W), y)
    a, b = X(x0), X(x0 + W - 1)
    step = STEP[back][0]
    ex = a + step                                   # the column outside the `out` end
    fc = X(x0 + W)                                  # the splitter's column, outside the far end
    p.add(SPLITTER, fc, y0 + 6, dir=back)           # facing the out end: outputs (b, y0+6), (b, y0+7)
    p.belt([(b, y0 + 6), (a, y0 + 6)], item=BELT, last="north")
    p.belt([(b, y0 + 7), (b, y0 + 8)], item=BELT, last="south")
    p.belt([(b, y0 + 9), (a, y0 + 9)], item=BELT, last="south")
    p.belt([(b, y0), (ex, y0), (ex, y0 + 14)], item=BELT, last="south")
    p.belt([(b, y0 + 15), (ex, y0 + 15)], item=BELT, last=back)
    return {"ore_in": (fc - step, y0 + 6), "ore_dir": back, "plates_out": (ex + step, y0 + 15), "plates_dir": back,
            "pole": (X(x0), y0 + 5), "far": b, "box": (min(a, b, fc) - 1, y0, max(a, b, fc) + 2, y0 + BLOCK_ROWS),
            "furnaces": 2 * n, "n": n}


def gate_pair(p, ga, gb, sy):
    """A fast splitter facing north whose left output runs north into gate a and right output
    into gate b (gb = ga + 3, same row). The splitter's top-left tile is (ga, sy); it is fed
    from the south at (ga, sy + 1). Returns the inlet tile."""
    (ax, ay), (bx_, by) = ga, gb
    p.add(SPLITTER, ax, sy, dir="north")
    p.belt([(ax, sy - 1), (ax, ay + 1)], item=BELT, last="north")
    p.belt([(ax + 1, sy - 1), (ax + 1, sy - 2), (bx_, sy - 2), (bx_, by + 1)], item=BELT, last="north")
    return (ax, sy + 1)


def keep_clear(p, cell, open_tiles):
    """Tiles a trunk may not use: the cell's own box (its south rows) and the gates' feed rows
    (from the gate row down to one row below the splitters' inlets) across every gate, but for
    `open_tiles`: each trunk comes up from the south into its own splitter (or gate), so the
    other gates' approach columns stay open."""
    x = json.loads((PLANS / f"{cell}.json").read_text(encoding="utf-8"))["x"]
    bx1, by1, bx2, by2 = x["box"]
    xs = [g["at"][0] for g in x["gates"].values()]
    gy = x["gate_y"]
    held = {(i, j) for i in range(bx1, bx2) for j in range(max(by1, by2 - 30), by2)}
    held |= {(i, j) for i in range(min(xs) - 1, max(xs) + 2) for j in range(gy + 1, gy + SPLIT_ROW + 3)}
    held -= set(p.tiles)
    held -= {tuple(t) for t in open_tiles}
    p.held |= held


SPLIT_ROW = 7          # a gate pair's splitter stands this many rows south of the gates


def nearest_pole(p, at, radius=200):
    """Nearest standing pole of another plan (a powered network is assumed for it); this plan's
    own standing poles do not count: they are only powered once its line reaches the grid."""
    best = None
    for t, name in p.world.solid.items():
        if name in ("small-electric-pole", "medium-electric-pole", "big-electric-pole", "substation") and t not in p.ignore:
            d = math.dist(t, at)
            if d <= radius and (best is None or d < best[0]):
                best = (d, t)
    return best[1] if best else None


POLES = ("small-electric-pole", "medium-electric-pole", "big-electric-pole", "substation")


def standing_line(p, at):
    """Our own standing poles (last version of this plan, built) that chain from `at` to a pole
    of another plan, hops of at most WIRE: the tiles in order, or None."""
    ours = {t for t in p.ignore if p.world.solid.get(t) in POLES}
    others = [t for t, name in p.world.solid.items() if name in POLES and t not in p.ignore
              and abs(t[0] - at[0]) < 250 and abs(t[1] - at[1]) < 250]
    prev, todo = {tuple(at): None}, [tuple(at)]
    while todo:
        cur = todo.pop(0)
        if cur != tuple(at) and any(math.dist(cur, o) <= WIRE for o in others):
            line = []
            while cur is not None:
                line.append(cur)
                cur = prev[cur]
            return line[::-1][1:] or None
        for t in ours:
            if t not in prev and math.dist(cur, t) <= WIRE:
                prev[t] = cur
                todo.append(t)
    return None


def power(p, at):
    """Medium poles from tile `at` (a pole of this plan) to the nearest standing pole. A line of
    ours that already stands from `at` to another plan's pole is kept as it is (regenerating
    must not scrap built poles for a line of the same use)."""
    kept = standing_line(p, at)
    if kept:
        for t in kept:
            if t not in p.tiles:
                p.add(p.world.solid[t], *t)     # as Plan.wire: a pole another plan shares stays shared
        return kept[-1]
    to = nearest_pole(p, at)
    if to is None:
        p.problems.append(f"no standing pole within 200 tiles of {at}")
        return None
    p.wire(at, to, reach=WIRE, item=POLE)
    return to


def free_box(p, box):
    x1, y1, x2, y2 = box
    return all(p._can(x, y) for x in range(x1, x2) for y in range(y1, y2))


def find_block_site(p, n, area, ns, out="west", near=None):
    """Top-left (x0, y0) of a free furnace block in `area` (x1, y1, x2, y2) with one free tile
    all round: the one nearest `near` (default: the area's north-west corner)."""
    x1, y1, x2, y2 = area
    W, H = 3 * n + 6, BLOCK_ROWS + 2
    near = near or (x1, y1)
    cands = sorted(((math.dist((x + W / 2, y + H / 2), near), x, y) for y in range(y1, y2 - H) for x in range(x1, x2 - W)))
    for _, x, y in cands:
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
    p = feed_plan("v2-feed-copper-1")
    taken = taken_ore(p)
    # strips beside x-copper-01's (x 207..223): belt columns 203 and 227 (drills x 200..206, 224..230)
    n1, top1, m1 = drill_strip(p, "copper-ore", 203, 171, 206, taken)
    n2, top2, m2 = drill_strip(p, "copper-ore", 227, 171, 206, taken | m1)
    drills = n1 + n2
    g = _game()
    ore = sum(min(LANE * 2, k * g.drill("copper-ore")) for k in (n1, n2))
    n = max(1, math.ceil(ore / FURNACE_RATE / 2))
    if n > YELLOW_LANE / FURNACE_RATE:
        p.problems.append(f"{n} furnaces a row exceed a fast lane")
    ga, gb = G["copper-plate@a"], G["copper-plate@b"]
    inlet = (ga[0] + 1, ga[1] + SPLIT_ROW + 1)          # v2-feed-copper-0's gate splitter, east input
    keep_clear(p, cell, [inlet, (inlet[0], inlet[1] + 1)])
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
    r = g.drill("copper-ore")
    west, east = p.strip_sides
    ore_lane = r * (max(west.values()) + n2)        # the east strip side-loads one lane of the west one
    tiered(p, lane=max(ore_lane, n * FURNACE_RATE), swing=FURNACE_RATE)
    rate = min(ore, 2 * n * FURNACE_RATE)
    info = {"kind": "feed", "cell": cell, "item": "copper-plate", "gates": ["copper-plate@a", "copper-plate@b"],
            "drills": drills, "ore_per_min": round(ore), "furnaces": 2 * n, "per_lane": n,
            "gives": {"copper-plate": round(rate)}, "block": list(blk["box"])}
    p.description = (f"Copper for {cell}: {drills} electric drills on the free west and east edges of copper patch 11 "
                     f"(x-copper-01 mines its middle), {round(ore)} ore/min by one fast belt to {2 * n} electric furnaces "
                     f"in two rows of {n} (one row per lane) at {site}, {round(rate)} copper-plate/min into the east input "
                     f"{inlet} of v2-feed-copper-0's splitter on gates a {ga[:2]} and b {gb[:2]}. agent/cellfeed.py")
    return p, info


MALL_COPPER = (164, 150)      # mall-feed's copper branch: fast splitter at (165.5,150) facing west (2026-12-20)
MALL_COPPER_RATE = 900        # what x-copper-01 sends past its depot at most


def feed_copper_0(cell=CELL):
    """Copper, smallest first: mall-feed's branch after x-copper-01's depot, from (164,150) west
    and south to a splitter on copper gates a and b (its west input). v2-feed-copper-1 joins on
    the splitter's east input. Up to 900/min, one yellow belt (450 a lane)."""
    G = gates(cell)
    ns = nests()
    p = feed_plan("v2-feed-copper-0")
    ga, gb = G["copper-plate@a"], G["copper-plate@b"]
    inlet = gate_pair(p, ga[:2], gb[:2], ga[1] + SPLIT_ROW)
    keep_clear(p, cell, [inlet, (inlet[0], inlet[1] + 1), (inlet[0] + 1, inlet[1]), (inlet[0] + 1, inlet[1] + 1)])
    route(p, MALL_COPPER, inlet, last="north", ns=ns)
    # its own 900 (450 a lane) on the trunk; after the splitter half of it plus half of copper-1's
    tiered(p, lane=max(MALL_COPPER_RATE / 2, (MALL_COPPER_RATE + 525) / 4), swing=0)
    info = {"kind": "feed", "cell": cell, "item": "copper-plate", "gates": ["copper-plate@a", "copper-plate@b"],
            "from": "mall-feed", "gives": {"copper-plate": MALL_COPPER_RATE}, "start": list(MALL_COPPER)}
    p.description = (f"Copper for {cell}: mall-feed's branch after x-copper-01's depot from {MALL_COPPER} to a splitter "
                     f"into copper gates a {ga[:2]} and b {gb[:2]}: up to {MALL_COPPER_RATE} copper-plate/min "
                     "(v2-feed-copper-1 joins on the splitter's east input). agent/cellfeed.py")
    return p, info


def feed_iron_1(cell=CELL):
    """Iron: x-iron-01's plate belt goes on past its 16 builder chests (they keep first pick)
    from (184,278) west to the iron gates a and b through a fast splitter. Up to 330/min."""
    G = gates(cell)
    ns = nests()
    p = feed_plan("v2-feed-iron-1")
    src = json.loads((PLANS / "x-iron-01.json").read_text(encoding="utf-8"))
    x = src["x"]
    start = tuple(x["plates_next"])
    ga, gb = G["iron-plate@a"], G["iron-plate@b"]
    inlet = gate_pair(p, ga[:2], gb[:2], ga[1] + SPLIT_ROW)
    keep_clear(p, cell, [inlet, (inlet[0], inlet[1] + 1)])
    # the builders stand beside x-iron-01's depot chests: no belt on those tiles
    stands = [(math.floor(d["stand"][0]), math.floor(d["stand"][1])) for d in src.get("depots") or []]
    route(p, start, inlet, last="north", ns=ns, avoid=stands)
    # its own 330/min on two lanes, and what v2-feed-iron-2 leaves after the steel branch on the
    # splitter's other input: at most half of each per lane after the splitter
    tiered(p, lane=x["gives"]["iron-plate"] / 2 + (CHAIN_ORE - 525) / 2, swing=0)
    rate = x["gives"]["iron-plate"]
    info = {"kind": "feed", "cell": cell, "item": "iron-plate", "gates": ["iron-plate@a", "iron-plate@b"],
            "from": "x-iron-01", "gives": {"iron-plate": rate}, "start": list(start)}
    shared = bool(x.get("share"))
    p.description = (f"Iron for {cell}: x-iron-01's plates from {start} "
                     + ("(the free output of the splitter ahead of its builders' chests: at least half, all once they are full) "
                        if shared else "(past its builders' chests: only once they are full) ")
                     + f"to a fast splitter into iron gates a {ga[:2]} and b {gb[:2]}: up to {rate} iron-plate/min. agent/cellfeed.py")
    return p, info


CHAIN_HANDOVER = (240, 296)   # x-chain-01's ore belt ends at (240,297) facing north (expand.py patch, 2026-12-20)
CHAIN_ORE = 840               # its 28 drills (bin/expand: x-chain-01 'mine')
# Builders' chests on v2-feed-iron-2's plate route (8 stacks each). 0 since v2-cell-1a stands: the
# chests sat ahead of the cell's gates and took every plate the steel branch left, so the cell's
# gear and circuit rows got none (2026-12-20); the builders draw from the depots elsewhere.
IRON_2_DEPOT = 0


def straight_run(entities, skip=2):
    """The longest straight east/west stretch of belt among `entities` (a route just laid):
    (first tile after `skip` tiles, direction, length) or None."""
    runs = {}
    for e in entities:
        if e["item"].endswith("transport-belt") and e.get("dir") in ("east", "west"):
            runs.setdefault((e["dir"], math.floor(e["y"])), set()).add(math.floor(e["x"]))
    best = None
    for (d, y), xs in runs.items():
        step = 1 if d == "east" else -1
        for x in xs:
            if x - step in xs:
                continue                                  # not the head of a stretch
            n = 0
            while x + n * step in xs:
                n += 1
            if best is None or n > best[2]:
                best = ((x + skip * step, y), d, n)
    return best


def feed_iron_2(cell=CELL):
    """Iron and the steel branch: x-chain-01's ore (28 drills, 840/min), cut at the patch, into
    24 electric furnaces (12 a row, one row per lane); the plates go through a fast splitter
    whose left (south) output has priority and runs to v2-feed-steel-1, the right one into
    the second input of v2-feed-iron-1's gate splitter. Alone (no steel plan) all plates go
    to the iron gates."""
    G = gates(cell)
    ns = nests()
    p = feed_plan("v2-feed-iron-2")
    ga = G["iron-plate@a"]
    inlet = (ga[0] + 1, ga[1] + SPLIT_ROW + 1)          # v2-feed-iron-1's splitter, east input
    keep_clear(p, cell, [inlet, (inlet[0], inlet[1] + 1)])
    g = _game()
    n = math.ceil(CHAIN_ORE / FURNACE_RATE / 2)
    if n > YELLOW_LANE / FURNACE_RATE:
        p.problems.append(f"{n} furnaces a row exceed a fast lane")
    site = find_block_site(p, n, (40, ga[1] + 9, 236, ga[1] + 70), ns, near=(170, ga[1] + 30))
    if site is None:
        p.problems.append("no free ground for the furnace block")
        return p, {}
    blk = furnace_block(p, *site, n, out="west")
    sx, sy = blk["plates_out"]
    p.add(SPLITTER, sx, sy, dir="west", priority="left")   # facing west, left = the south output
    branch = (sx - 1, sy + 1)
    p.add(BELT, *branch, dir="west")                        # stub: v2-feed-steel-1 goes on from its west
    n0 = len(p.entities)
    route(p, (sx - 1, sy), inlet, last="north", ns=ns)
    # Builders' depot chests on the plate route's long straight (as on x-iron-01, they fill
    # first): until v2-cell-1a stands its gates are a dead end and 840 plates/min stood still
    # behind them (2026-12-20); now they are the builders' iron for the cell next door. After
    # the splitter: the steel branch keeps its priority, and once it backs up all goes here.
    run = straight_run(p.entities[n0:])
    p.depots = []
    if not IRON_2_DEPOT:
        pass
    elif run is None or run[2] < 3 * IRON_2_DEPOT // 4 + 4:
        p.problems.append(f"no straight stretch on the plate route for {IRON_2_DEPOT} depot chests")
    else:
        from .expand import tap
        dep = tap(p, g, run[0], run[1], IRON_2_DEPOT, "iron-plate", bar=8)
        p.depots = dep["depots"]
        if len(p.depots) < IRON_2_DEPOT // 2:
            p.problems.append(f"only {len(p.depots)} depot chests fit beside the plate route")
        if dep["pole"]:
            power(p, dep["pole"])
    route(p, CHAIN_HANDOVER, blk["ore_in"], last=blk["ore_dir"], ns=ns)
    power(p, blk["pole"])
    tiered(p, lane=max(n * FURNACE_RATE, CHAIN_ORE / 2), swing=FURNACE_RATE)
    rate = min(CHAIN_ORE, 2 * n * FURNACE_RATE)
    info = {"kind": "feed", "cell": cell, "item": "iron-plate", "gates": ["iron-plate@a", "iron-plate@b"],
            "from": "x-chain-01", "ore_in": list(CHAIN_HANDOVER), "furnaces": 2 * n, "per_lane": n,
            "gives": {"iron-plate": round(rate)}, "steel_branch": [branch[0] - 1, branch[1]], "block": list(blk["box"]),
            "depot_chests": len(p.depots)}
    p.description = (f"Iron for {cell}: x-chain-01's ore ({CHAIN_ORE}/min) from {CHAIN_HANDOVER} into {2 * n} electric furnaces "
                     f"in two rows of {n} (one row per lane) at {site}; {round(rate)} iron-plate/min to a fast splitter whose "
                     f"south output has priority (v2-feed-steel-1 takes up to 525/min there), the rest into the east input of "
                     f"v2-feed-iron-1's gate splitter {inlet}. agent/cellfeed.py")
    return p, info


def feed_steel_1(cell=CELL):
    """Steel: 14 electric furnaces (7 a row) on the iron plates of v2-feed-iron-2's priority
    branch (525 iron/min in), 105 steel/min straight north into the steel gate."""
    G = gates(cell)
    ns = nests()
    p = feed_plan("v2-feed-steel-1")
    gx, gy = G["steel-plate"][:2]
    keep_clear(p, cell, [(gx, y) for y in range(gy + 1, gy + SPLIT_ROW + 3)])
    src = json.loads((PLANS / "v2-feed-iron-2.json").read_text(encoding="utf-8"))["x"]["steel_branch"]
    n = math.ceil(G["steel-plate"][3] / STEEL_RATE / 2)
    site = find_block_site(p, n, (40, gy + 9, 236, gy + 70), ns, near=(gx, gy + 20))
    if site is None:
        p.problems.append("no free ground for the furnace block")
        return p, {}
    blk = furnace_block(p, *site, n, out="east")
    route(p, tuple(src), blk["ore_in"], last=blk["ore_dir"], ns=ns)
    route(p, blk["plates_out"], (gx, gy + 1), last="north", ns=ns)
    power(p, blk["pole"])
    tiered(p, lane=5 * 2 * n * STEEL_RATE / 2, swing=5 * STEEL_RATE)
    rate = 2 * n * STEEL_RATE
    info = {"kind": "feed", "cell": cell, "item": "steel-plate", "gates": ["steel-plate"], "from": "v2-feed-iron-2",
            "furnaces": 2 * n, "per_lane": n, "gives": {"steel-plate": rate}, "takes": {"iron-plate": rate * 5},
            "block": list(blk["box"])}
    p.description = (f"Steel for {cell}: {2 * n} electric furnaces in two rows of {n} at {site} on the iron plates of "
                     f"v2-feed-iron-2's priority branch ({rate * 5:g} iron/min in), {rate:g} steel-plate/min north into the "
                     f"steel gate ({gx},{gy}). agent/cellfeed.py")
    return p, info


# Belt A of the east plant (2026-12-20): its 30 steel furnaces (rows y -18, -8, 2, 12 at x 407..424;
# 6 + 8 + 8 + 8) can make 1,125 plates/min, but belt A's old route (the trunk west along y = -27 to
# the old base bus) takes about 100 of them: bin/doctor showed 28 of the 30 output-blocked while the
# cell's iron gates got a third of their need. x-east-plant puts a splitter into belt A's column at
# EAST_TAP with priority to the old route (expand.EAST["taps"]); its left output starts here.
EAST_TAP = (399, -22)              # top-left tile of the splitter, facing north (x-east-plant's piece)
EAST_A_FURNACES = 30
EAST_A_OLD_USE = 250               # what the old route keeps taking: ~100 measured, the rest margin
EAST_START = (399, -23)            # the splitter's left output
# corridors chosen by hand (route_legs): south in x 391..396 west of the plant (free from y -22
# to 60), west along y ~59 through cell (0,0), south on x 262 (free from y 60 to 300), west along
# y ~295 under the trunks of the other gates to the approach of the iron gates
EAST_VIA = [((395, -14), "south"), ((395, 57), "south"), ((264, 59), "west"), ((262, 62), "south"),
            ((262, 293), "south"), ((101, 295), "west")]


def gate_approach(p, ga, gb):
    """The last tiles of a trunk that serves both iron gates beside the gate pair of
    v2-feed-iron-1 (gates a, b and its splitter stand): a splitter facing north whose right
    input is fed from the south at (gb.x, SPLIT_ROW + 11 below the gates), left output up
    column a + 2 (under the trunks on rows SPLIT_ROW + 5 and the b-branch row SPLIT_ROW - 2) and
    west onto gate a's column (a side-load, its east lane), right output straight up column b into
    the b-branch's corner (b's own belt then carries this trunk and the pair's half side-loads it).
    Each gate gets what the other leaves: a full branch backs up and the splitter sends the rest
    to the other. Returns the inlet tile."""
    (ax, ay), (bx_, by) = ga, gb
    sy = ay + SPLIT_ROW + 10                       # splitter row (293 for gates at 276)
    p.add(SPLITTER, ax + 2, sy, dir="north")       # tiles (ax+2, sy) left, (ax+3 = bx, sy) right
    cx = ax + 2
    # a: up column a + 2, under the pair's trunk row (sy - 5) and the b-branch row (ay + 5)
    p.belt([(cx, sy - 1), (cx, sy - 3)], item=BELT, last="north")
    p.add(UG, cx, sy - 4, dir="north", ug="input")
    p.add(UG, cx, sy - 6, dir="north", ug="output")
    p.belt([(cx, sy - 7), (cx, ay + 7)], item=BELT, last="north")
    p.add(UG, cx, ay + 6, dir="north", ug="input")
    p.add(UG, cx, ay + 4, dir="north", ug="output")
    p.belt([(cx, ay + 3), (ax + 1, ay + 3)], item=BELT, last="west")   # side-loads gate a's column
    # b: straight up column b into the corner of the pair's b-branch (ay + 5)
    p.belt([(bx_, sy - 1), (bx_, sy - 3)], item=BELT, last="north")
    p.add(UG, bx_, sy - 4, dir="north", ug="input")
    p.add(UG, bx_, sy - 6, dir="north", ug="output")
    p.belt([(bx_, sy - 7), (bx_, ay + 6)], item=BELT, last="north")
    return (bx_, sy + 1)


def feed_iron_3(cell=CELL):
    """Iron: the east plant's belt A overflow (EAST_TAP, priority to its old route) by one belt
    of some 600 tiles to both iron gates (gate_approach)."""
    G = gates(cell)
    ns = nests()
    p = feed_plan("v2-feed-iron-3")
    ga, gb = G["iron-plate@a"], G["iron-plate@b"]
    inlet = gate_approach(p, ga[:2], gb[:2])
    keep_clear(p, cell, [])
    route_legs(p, EAST_START, EAST_VIA + [(inlet, "north")], ns=ns)
    rate = EAST_A_FURNACES * FURNACE_RATE - EAST_A_OLD_USE
    # one belt, both lanes about even (belt A's sides 720/828 in x-east-plant): a lane carries half
    tiered(p, lane=rate / 2, swing=0)
    info = {"kind": "feed", "cell": cell, "item": "iron-plate", "gates": ["iron-plate@a", "iron-plate@b"],
            "from": "x-east-plant", "tap": list(EAST_TAP), "start": list(EAST_START),
            "gives": {"iron-plate": round(rate)}, "makes": EAST_A_FURNACES * FURNACE_RATE, "old_use": EAST_A_OLD_USE}
    p.description = (f"Iron for {cell}: the east plant's belt A overflow. x-east-plant's splitter at {EAST_TAP} (facing north, "
                     f"priority to belt A's old route west along y = -27) gives its left output {EAST_START} what the old route "
                     f"does not take: {EAST_A_FURNACES} steel furnaces make {EAST_A_FURNACES * FURNACE_RATE:g}/min, about "
                     f"{round(rate)} of it comes here. One belt south west of the plant, west through cell (0,0), south on "
                     f"x = 262, west along y = 295, into a splitter at {inlet[0] - 1},{inlet[1] - 1}: one side onto gate a's "
                     f"column {ga[:2]} (side-load), the other up gate b's column {gb[:2]}. agent/cellfeed.py")
    return p, info


# Plastic and sulfur, smallest first (2026-12-20): the north refinery block's plants stand
# full_output (the bus behind them is backed up). A splitter on each output belt sends a branch
# south to the cell's gate; until oil-block-0 has crude this is the cell's whole plastic and
# sulfur. Corridors by hand (route_legs): x 96..100 through the base, x 155/156 east of the cell.
PLASTIC_TAP = (50.5, -118.0, "west", "left")    # oil2-plastic's plate belt (y -118.5, west): left = south
SULFUR_TAP = (55.5, -132.0, "west", "right")    # oil-advanced's sulfur belt (y -131.5, west): right = north


# oil-block-0 brings its own lines into the plastic and sulfur gates (columns 115 and 116 north,
# then west along rows 278 and 277): the tap trunks side-load those columns
PLASTIC_JOIN = ((114, 292), "east")     # onto column 115's west lane
# corridors: east from the refinery block, south in x 96..100 through the base, east of the cell
# (x 148..156) down to its south side, west along y ~282 to oil-block-0's column
TRUNK_VIA = [((98, -110), "south"), ((98, -40), "south"), ((98, 60), "south"), ((156, 76), "south"),
             ((156, 272), "south")]
SULFUR_JOIN = ((117, 281), "west")      # onto column 116's east lane


def route_legs(p, a, legs, ns=()):
    """A long belt as several searches: `legs` is [(tile, dir)...]; each leg ends on its tile
    pointing `dir` and the next starts one tile on. Plan.route's search keeps a heading per
    tile, so one search over 400 tiles of dense base can loop back across its own belt;
    corridors chosen by hand do not."""
    for tile, d in legs:
        nxt = (tile[0] + STEPS[d][0], tile[1] + STEPS[d][1])
        route(p, a, tile, last=d, ns=ns, avoid=[nxt])     # arrive from the near side
        a = nxt


def _tap_feed(name, item, tap, gate, rate, src, cell, join, via=()):
    G = gates(cell)
    ns = nests()
    p = feed_plan(name)
    gx, gy = G[gate][:2]
    sx, sy, sdir, side = tap
    # the splitter itself replaces a belt of the source plan: its owner adds it there (as
    # mall-feed's copper branch), this plan starts on the branch tile
    # the branch tile: the splitter's prioritised output, one tile on in its direction
    bx = int(sx - 0.5) - 1 if side == "left" else int(sx - 0.5) - 1
    by = int(sy) if side == "left" else int(sy) - 1
    keep_clear(p, cell, [join[0]])
    route_legs(p, (bx, by), list(via) + [join], ns=ns)
    tiered(p, lane=rate, swing=0)
    info = {"kind": "feed", "cell": cell, "item": item, "gates": [gate], "from": src, "gives": {item: rate},
            "tap": [sx, sy], "start": [bx, by], "join": list(join[0])}
    p.description = (f"{item} for {cell}: a splitter (priority to the branch) on {src}'s {item} belt at ({sx},{sy}), the "
                     f"branch from ({bx},{by}) south onto oil-block-0's {item} line at {join[0]} into the gate ({gx},{gy}): up to {rate:g}/min while the bus behind "
                     "it is full; first in line once the branch has priority. agent/cellfeed.py")
    return p, info


def feed_plastic_1(cell=CELL):
    """Plastic: oil2-plastic's 3 plants (360/min at most, coal-bound by oil2-coal) to the plastic gate."""
    return _tap_feed("v2-feed-plastic-1", "plastic-bar", PLASTIC_TAP, "plastic-bar", 315, "oil2-plastic", cell, PLASTIC_JOIN, TRUNK_VIA)


def feed_sulfur_1(cell=CELL):
    """Sulfur: oil-advanced's sulfur plant (120/min at most) to the sulfur gate."""
    return _tap_feed("v2-feed-sulfur-1", "sulfur", SULFUR_TAP, "sulfur", 52.5, "oil-advanced", cell, SULFUR_JOIN, [((100, -110), "south"), ((100, -40), "south"), ((100, 60), "south"), ((158, 80), "south"), ((158, 260), "south")])


FEEDS = {"v2-feed-iron-1": feed_iron_1, "v2-feed-iron-3": feed_iron_3, "v2-feed-copper-0": feed_copper_0, "v2-feed-copper-1": feed_copper_1, "v2-feed-iron-2": feed_iron_2,
         "v2-feed-steel-1": feed_steel_1, "v2-feed-plastic-1": feed_plastic_1, "v2-feed-sulfur-1": feed_sulfur_1}


def _game():
    from .expand import Game
    return Game()


# ---------------------------------------------------------------- checks

def lane_loads(entities, rate=None):
    """[(belt tile, lane, furnaces, per_min)] of every belt lane furnaces' output inserters load,
    followed inside the plan to where the run ends (the 3x3 electric furnace included). `rate`:
    what one furnace makes a minute (FURNACE_RATE; STEEL_RATE for a steel block)."""
    rate = FURNACE_RATE if rate is None else rate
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
        n, r = load.get((t, lane), (0, 0.0))
        load[(t, lane)] = (n + 1, r + rate)
    return [(t, lane, n, rate) for (t, lane), (n, rate) in sorted(load.items())]


LANE_CAP = {"transport-belt": 450, "fast-transport-belt": 900, "express-transport-belt": 1350}


def lane_problems(name, entities, rate=None):
    out = []
    belts = {(math.floor(e["x"]), math.floor(e["y"])): e["item"] for e in entities if "belt" in e["item"]}
    for t, lane, n, rate in lane_loads(entities, rate):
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


def balance(cell=CELL, feeds=None):
    """What each raw item of `cell` needs against what the feed plans give, a minute:
    {item: {"need", "gates", "takes", "gives", "after", "short"}}. `need` = the cell's gates plus
    what feeds take from other feeds (steel takes 5 iron a plate from v2-feed-iron-2: that iron
    never reaches the iron gates). `after` is the part of `gives` that only arrives once some
    builders' chests ahead of it are full (a feed whose source sits behind fill-first depots).
    `short` = need - gives: what no feed brings even when everything runs."""
    feeds = feeds if feeds is not None else [json.loads((PLANS / f"{n}.json").read_text(encoding="utf-8")).get("x", {})
                                             for n in saved()]
    out = {}
    for key, item, rate in gate_items(cell):
        o = out.setdefault(item, {"need": 0.0, "gates": 0.0, "takes": 0.0, "gives": 0.0, "after": 0.0})
        o["need"] += rate
        o["gates"] += rate
    for x in feeds:
        if x.get("cell") != cell:
            continue
        for item, v in (x.get("takes") or {}).items():
            o = out.setdefault(item, {"need": 0.0, "gates": 0.0, "takes": 0.0, "gives": 0.0, "after": 0.0})
            o["need"] += v
            o["takes"] += v
        for item, v in (x.get("gives") or {}).items():
            o = out.setdefault(item, {"need": 0.0, "gates": 0.0, "takes": 0.0, "gives": 0.0, "after": 0.0})
            o["gives"] += v
            if behind_depots(x):
                o["after"] += v
    for o in out.values():
        o["short"] = max(0.0, o["need"] - o["gives"])
    return out


def behind_depots(x):
    """Builders' chests that fill before this feed gets anything: those of its source plan when
    the feed starts where that plan's plates leave its depot row (x-iron-01's plates_next)."""
    src = PLANS / f"{x.get('from', '')}.json"
    if not x.get("start") or not src.exists():
        return 0
    d = json.loads(src.read_text(encoding="utf-8"))
    if d.get("x", {}).get("share"):      # the depot row is one output of a splitter (expand.share): not ahead
        return 0
    return len(d.get("depots") or []) if d.get("x", {}).get("plates_next") == x["start"] else 0


def print_balance(cell=CELL):
    print(f"\n{cell}: need (gates + what feeds take) against what the feeds give, a minute")
    for item, o in sorted(balance(cell).items()):
        extra = f" + {o['takes']:g} taken by other feeds" if o["takes"] else ""
        after = f", {o['after']:g} of it only once builders' chests ahead of it are full" if o["after"] else ""
        mark = f"  SHORT {o['short']:g} ({o['gives'] / o['need']:.0%} covered)" if o["short"] > 1e-6 else "  ok"
        print(f"  {item:14} need {o['need']:7g} (gates {o['gates']:g}{extra})  gives {o['gives']:7g}{after}{mark}")


def check(names=None):
    from . import oil
    names = names or saved()
    ns = nests()
    problems = []
    for n in names:
        d = json.loads((PLANS / f"{n}.json").read_text(encoding="utf-8"))
        ents = d["entities"]
        problems += lane_problems(n, ents, (d.get("x") or {}).get("furnace_rate")) + nest_problems(n, ents, ns)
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
        info["tiering"] = getattr(p, "tiering", None)
        # the purple and yellow cells' overflow taps in this plan's belts (agent/pyfeed.py SPLICES)
        from .pyfeed import taps_into
        from .expand import splice
        for tl, d, prio in taps_into(name):
            p.entities, msgs = splice(p.entities, tl, d, prio, tiles=p.tiles)
            if msgs:
                raise SystemExit(f"{name}: the tap at {tl} for agent/pyfeed.py no longer fits: " + "; ".join(msgs))
        if not quiet:
            print(p.draw())
        p.save(x=info, **({"depots": p.depots} if getattr(p, "depots", None) else {}))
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
        print_balance()
        return
    if args[0] == "gen":
        names = [a for a in args[1:] if not a.startswith("-")] or None
        done = generate(names, quiet="-q" in args)
        sys.exit(1 if check(done) else 0)
    if args[0] == "check":
        bad = check()
        print_balance()
        sys.exit(1 if bad else 0)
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
