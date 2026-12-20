"""The north-west coal mine, densified (docs/outposts.md, "北西の炭鉱を密に").

  python3 -m agent.coalnw              generate plans/coal-nw-mine.json, print the picture, bill and numbers
  python3 -m agent.coalnw -q           the same without the picture
  python3 -m agent.coalnw numbers      the numbers only (nothing is written)
  python3 -m agent.coalnw check        bin/oil check of coal-nw-mine against every other plan

What limits the NW plant (2026-12-20, read from the game): both drill bands of coal-nw-1/-2
side-load the collector x = -388 from the west, so all their coal rides ONE lane of a yellow belt
(450/min). Live: collector lanes 4/0 items a tile, 13 of 32 drills working, the rest output-blocked.
The 33 boilers (coal-nw-1/-2, power2-nw-3) burn 891/min and coal-nw-export gets nothing.

The plan:
  1. the trunk, from the collector's head (-388,-369) past all 33 boilers to the start of
     coal-nw-export, in fast belts on the same tiles and the same way (the builder upgrades in place;
     `replace` marks them as laid over the other plans on purpose). The bands' lane takes 900/min.
  2. new electric drills on every free coal of the NW patches: the rest of the south patch around
     the black-start unit, and the north patch (-463..-430, -509..-475) beyond the lake. Bands
     of drills 7 rows apart (drill rows touching), units of two drills and a pole column (7 tiles).
  3. their coal goes on the OTHER lane of the trunk: the south bands side-load the collector's
     east lane at (-388,-369) from (-387,-369); the north bands come round the lake's east shore and
     dive under the collector at y = -413 to side-load the trunk x = -386's west lane, before
     boiler 0. The boilers (upstream) take first, the rest flows on into coal-nw-export.
  4. every pole of the mine is on the island side of the black-start switch (outposts.NW_GATE):
     outposts.gate_problems runs on the plan.
coal-nw-export stays yellow while the surplus fits one belt (900/min); above that the generator
upgrades it too (the same way as the trunk).
"""
import json
import sys

from . import layout
from .layout import STEP, OPPOSITE, Plan

NAME = "coal-nw-mine"
SEARCH = (-480, -520, -370, -340)     # where to look for NW coal (bounded box of world.db rows)
TRUNK_HEAD = (-388, -369)             # collector's first tile (coal-nw-1, flows north)
SOUTH_IN = (-387, -369)               # west-facing belt: side-loads the collector's east lane
NORTH_IN = (-390, -413)               # east-facing belt, then an underground under the collector:
NORTH_UG = ((-389, -413), (-387, -413))  # exit side-loads the trunk (-386,-413)'s west lane
TRUNK_PLANS = ("coal-nw-1", "coal-nw-2", "power2-nw-3")
EXPORT = "coal-nw-export"
BOILER_PLANS = ("coal-nw-1", "coal-nw-2", "power2-nw-3")
OLD_DRILL_PLANS = ("coal-nw-1", "coal-nw-2")
ISLAND_POLE_PLANS = ("coal-nw-1", "coal-nw-2")

BASE_DRILL = 30.0       # coal/min of an electric drill (speed 0.5, coal mining time 1)
BOILER = 27.0           # coal/min of a boiler at 1.8 MW
BOILER_MW = 1.8
LANE = {"transport-belt": 450.0, "fast-transport-belt": 900.0, "express-transport-belt": 1350.0}
MIN_ORE = 10            # coal tiles under a drill's 5 x 5 area
BAND = 7                # rows from one band's belt to the next (3 drill rows, belt, 3 drill rows)
UNIT = 7                # columns of a unit: two drills and the pole column

# --- numbers (pure) ----------------------------------------------------------------------------


def drill_rate(levels):
    """coal/min of one electric drill with `levels` of mining productivity (+10% each)."""
    return BASE_DRILL * (1 + 0.1 * levels)


def productivity_levels(world):
    try:
        return world.db.execute("select count(*) from tech where name like 'mining-productivity-%' "
                                "and researched = 1").fetchone()[0]
    except Exception:
        return 0


def flow(old_drills, new_drills, boilers, rate, lane=LANE["fast-transport-belt"],
         export_belt="transport-belt"):
    """Coal a minute through the NW trunk. The old bands ride one lane, the new drills the other;
    the boilers take first, the rest goes into the export (two lanes of `export_belt`)."""
    west = min(old_drills * rate, lane)
    east = min(new_drills * rate, lane)
    trunk = west + east
    burnt = min(boilers * BOILER, trunk)
    surplus = trunk - burnt
    export = min(surplus, 2 * LANE[export_belt])
    return {"mined_max": (old_drills + new_drills) * rate, "west": west, "east": east, "trunk": trunk,
            "burnt": burnt, "boilers_fed": burnt / BOILER, "mw_local": burnt / BOILER * BOILER_MW,
            "surplus": surplus, "export": export, "mw_export": export / BOILER * BOILER_MW,
            "blocked": (old_drills + new_drills) * rate - trunk,
            "new_useful": lane / rate}


def raw_cost(bill, ingredients, base=("iron-plate", "copper-plate", "steel-plate", "stone", "wood")):
    """{base item: amount} for a bill {item: count}, expanded by `ingredients`
    {recipe: [(item, amount)]} (recipes that make one item; the ones here all do except the
    copper cable, two a craft: given as 0.5)."""
    out = {}

    def add(item, n):
        if item in base or item not in ingredients:
            out[item] = out.get(item, 0) + n
            return
        for sub, k in ingredients[item]:
            add(sub, n * k)
    for item, n in bill.items():
        add(item, n)
    return out


def recipe_table(world):
    ings = {}
    try:
        rows = world.db.execute("select i.recipe, i.item, i.amount, p.amount from ingredient i join product p "
                                "on p.recipe = i.recipe and p.item = i.recipe where i.fluid = 0").fetchall()
    except Exception:
        return ings
    for recipe, item, amount, made in rows:
        ings.setdefault(recipe, []).append((item, amount / (made or 1)))
    return ings


# --- belts of other plans ----------------------------------------------------------------------


def tile(e):
    return (int(e["x"] // 1), int(e["y"] // 1))


def belt_tiles(names, plans_dir=None):
    """{tile: entity} of the belt pieces (belt, underground) in the named plans; the first plan
    that names a tile wins."""
    plans_dir = plans_dir or layout.PLANS
    out = {}
    for n in names:
        path = plans_dir / f"{n}.json"
        if not path.exists():
            continue
        for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
            if layout.base(e["item"]) in ("transport-belt", "underground-belt"):
                out.setdefault(tile(e), {**e, "_plan": n})
    return out


def trace(belts, start, limit=5000):
    """The belt chain from `start` downstream: [(tile, entity)], following each piece's direction,
    an underground input to its output. Stops where no piece continues the chain (or at a loop)."""
    out, seen, t = [], set(), tuple(start)
    while t in belts and t not in seen and len(out) < limit:
        e = belts[t]
        seen.add(t)
        out.append((t, e))
        d = e.get("dir", "north")
        dx, dy = STEP[d]
        if layout.base(e["item"]) == "underground-belt" and e.get("ug") == "input":
            reach = layout.UG_REACH.get(e["item"], 5) + 1
            nxt = next(((t[0] + dx * k, t[1] + dy * k) for k in range(1, reach + 1)
                        if belts.get((t[0] + dx * k, t[1] + dy * k), {}).get("ug") == "output"
                        and belts[(t[0] + dx * k, t[1] + dy * k)].get("dir", "north") == d), None)
            if nxt is None:
                break
            t = nxt
            continue
        t = (t[0] + dx, t[1] + dy)
        # a piece pointing back into this one is no continuation
        if t in belts and belts[t].get("dir", "north") == OPPOSITE[d]:
            break
    return out


# --- drills ------------------------------------------------------------------------------------


def coal_patches(world, box=SEARCH, ore="coal"):
    """Patches (sets of tiles) of `ore` inside `box`, 8-connected, largest first."""
    x1, y1, x2, y2 = box
    todo = {t for t, (n, _) in world.ore.items() if n == ore and x1 <= t[0] <= x2 and y1 <= t[1] <= y2}
    out = []
    while todo:
        stack = [todo.pop()]
        group = set(stack)
        while stack:
            x, y = stack.pop()
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    n = (x + dx, y + dy)
                    if n in todo:
                        todo.discard(n)
                        group.add(n)
                        stack.append(n)
        out.append(group)
    return sorted(out, key=len, reverse=True)


def bbox(tiles):
    xs, ys = [t[0] for t in tiles], [t[1] for t in tiles]
    return min(xs), min(ys), max(xs), max(ys)


def drill_ok(p, x, y, busy, ore="coal"):
    cells = [(x + i, y + j) for i in range(3) for j in range(3)]
    if any(c in busy or not p._can(*c) for c in cells):
        return False
    area = [p.world.ore.get((x + i, y + j), ("",))[0] for i in range(-1, 4) for j in range(-1, 4)]
    return area.count(ore) >= MIN_ORE and not any(n and n != ore for n in area)


def try_band(p, by, x1, x2, xoff, busy=frozenset()):
    """A band of drills on belt row `by` between columns x1..x2 (the drills' own tiles may
    reach two columns past either end), units starting at x1 - 2 + xoff. Not laid, only found:
    {drills: [(x, y, facing)], poles: [tile], belt: (xa, xb), units}. The band is the run of
    neighbouring units with the most drills whose belt and pole tiles are free."""
    runs, cur = [], []
    ux = x1 - 2 + xoff - UNIT
    while ux <= x2:
        ux += UNIT
        here = []
        taken = set(busy)
        for dx in (0, 3):
            for dy, facing in ((-3, "south"), (1, "north")):
                if drill_ok(p, ux + dx, by + dy, taken):
                    here.append((ux + dx, by + dy, facing))
                    taken.update((ux + dx + i, by + dy + j) for i in range(3) for j in range(3))
        belt_free = all(p._can(x, by) and (x, by) not in busy for x in range(ux, ux + 6))
        pole = lambda px: next(((px, py) for py in (by - 1, by + 1)
                                if p._can(px, py) and (px, py) not in taken), None)
        left, right = pole(ux - 1), pole(ux + 6)
        joins = cur and all(p._can(x, by) for x in (ux - 1,))   # the pole column's belt tile
        if here and belt_free and left and right and (not cur or joins):
            cur.append({"ux": ux, "drills": here, "poles": [left, right]})
            continue
        if cur:
            runs.append(cur)
        cur = [{"ux": ux, "drills": here, "poles": [left, right]}] if here and belt_free and left and right else []
    if cur:
        runs.append(cur)
    if not runs:
        return None
    best = max(runs, key=lambda r: sum(len(u["drills"]) for u in r))
    drills = [d for u in best for d in u["drills"]]
    poles = []
    for u in best:
        for t in u["poles"]:
            if t not in poles:
                poles.append(t)
    return {"by": by, "drills": drills, "poles": poles, "belt": (best[0]["ux"], best[-1]["ux"] + 5),
            "units": len(best), "unit_list": best}


def pack(p, box, busy=frozenset()):
    """Bands over `box` (x1, y1, x2, y2 of the coal), the row phase that fits the most drills;
    each band picks its own column phase. Returns the bands (not laid)."""
    x1, y1, x2, y2 = box
    best = []
    for y0 in range(BAND):
        bands, used = [], set(busy)
        by = y1 - 2 + y0
        while by - 3 <= y2 + 1:
            options = [b for b in (try_band(p, by, x1, x2, xo, used) for xo in range(UNIT)) if b]
            if options:
                b = max(options, key=lambda b: (len(b["drills"]), -b["units"]))
                bands.append(b)
                for x, y, _ in b["drills"]:
                    used.update((x + i, y + j) for i in range(3) for j in range(3))
                used.update(b["poles"])
                used.update((x, b["by"]) for x in range(b["belt"][0], b["belt"][1] + 1))
            by += BAND
        if sum(len(b["drills"]) for b in bands) > sum(len(b["drills"]) for b in best):
            best = bands
    return best


# --- laying ------------------------------------------------------------------------------------


class Snapshot:
    """Undo for a Plan: what an attempt added is taken back when it made problems."""

    def __init__(self, p):
        self.p, self.n, self.k = p, len(p.entities), len(p.problems)
        self.tiles = dict(p.tiles)

    def failed(self):
        return len(self.p.problems) > self.k

    def undo(self):
        p = self.p
        del p.entities[self.n:]
        del p.order[self.n:]
        del p.problems[self.k:]
        p.tiles = self.tiles


def lay_band(p, b, item="transport-belt"):
    for x, y, facing in b["drills"]:
        p.add("electric-mining-drill", x, y, dir=facing)
    for t in b["poles"]:
        p.add("small-electric-pole", *t)
    xa, xb = b["belt"]
    p.belt([(xa, b["by"]), (xb, b["by"])], item=item)
    return (xb, b["by"])


def side_spots(p, feeder):
    """Tiles from which a belt facing the feeder side-loads it: next to a straight piece of it
    (the piece behind it in the feeder points into it), off its own line."""
    out = []
    for t in feeder:
        e = p.entities[p.tiles[t]]
        if layout.base(e["item"]) != "transport-belt":
            continue
        d = e.get("dir", "north")
        back = (t[0] - STEP[d][0], t[1] - STEP[d][1])
        if back not in feeder or p.entities[p.tiles[back]].get("dir", "north") != d:
            continue
        for side in ("north", "south", "east", "west"):
            if side in (d, OPPOSITE[d]):
                continue
            s = (t[0] + STEP[side][0], t[1] + STEP[side][1])
            if p._can(*s):
                out.append((s, OPPOSITE[side]))
    return out


def join(p, start, feeder, tries=12):
    """Route a belt from `start` into the side of the feeder (a list of this plan's belt tiles),
    nearest spot first. Returns the tiles laid, or None."""
    spots = sorted(side_spots(p, set(feeder)), key=lambda s: abs(s[0][0] - start[0]) + abs(s[0][1] - start[1]))
    for spot, facing in spots[:tries]:
        snap = Snapshot(p)
        p.route(start, spot, last=facing)
        if not snap.failed():
            return [t for t, i in p.tiles.items() if i >= snap.n]
        snap.undo()
    return None


def belt_item(rate_per_lane):
    for item in ("transport-belt", "fast-transport-belt", "express-transport-belt"):
        if rate_per_lane <= LANE[item] + 1e-6:
            return item
    return "express-transport-belt"


def retier(p, since, item):
    """Name the belt pieces laid since entity index `since` by the tier `item` (its chain)."""
    ug = {"transport-belt": "underground-belt", "fast-transport-belt": "fast-underground-belt",
          "express-transport-belt": "express-underground-belt"}[item]
    for e in p.entities[since:]:
        if layout.base(e["item"]) == "transport-belt":
            e["item"] = item
        elif layout.base(e["item"]) == "underground-belt":
            e["item"] = ug


def nearest_island_pole(p, near, plans=ISLAND_POLE_PLANS):
    from .outposts import on_base_side
    poles = [t for t, (plan, item) in p.reserved.items()
             if plan in plans and item == "small-electric-pole" and not on_base_side(t, plan)]
    return min(poles, key=lambda t: (t[0] - near[0]) ** 2 + (t[1] - near[1]) ** 2) if poles else None


def trim(b, keep):
    """Band b with at most `keep` drills: units dropped from the far (west) end, the belt flows east."""
    units = [dict(u, drills=list(u["drills"])) for u in b["unit_list"]]
    while len(units) > 1 and sum(len(u["drills"]) for u in units[1:]) >= keep:
        units.pop(0)
    while units and sum(len(u["drills"]) for u in units) > keep:
        units[0]["drills"].pop(0)
    units = [u for u in units if u["drills"]] if keep else []
    if not units:
        return None
    poles = []
    for u in units:
        poles += [t for t in u["poles"] if t not in poles]
    return {**b, "drills": [d for u in units for d in u["drills"]], "poles": poles, "unit_list": units,
            "belt": (units[0]["ux"], units[-1]["ux"] + 5), "units": len(units)}


def choose(bands, target, cap):
    """The bands nearest `target` first, trimmed to `cap` drills in all."""
    out, left = [], cap
    for b in sorted(bands, key=lambda b: abs(b["belt"][1] - target[0]) + abs(b["by"] - target[1])):
        t = trim(b, left) if len(b["drills"]) > left else b
        if t and t["drills"]:
            out.append(t)
            left -= len(t["drills"])
    return out


def region(p, name, bands, rate, target, last, then=None, held=(), box=None):
    """Lay the bands, then a feeder from the band nearest `target` to it; the other bands join
    that feeder from the side. Returns {name, drills, bands, rate, feeder, box}."""
    if not bands:
        return {"name": name, "drills": 0, "bands": 0}
    total = sum(len(b["drills"]) for b in bands) * rate
    feeder_item = belt_item(total)          # the feeder ends on one lane of the trunk
    for b in bands:
        side = max(sum(1 for d in b["drills"] if d[2] == f) for f in ("south", "north"))
        n0 = len(p.entities)
        b["end"] = lay_band(p, b)
        retier(p, n0, belt_item(side * rate))   # a lane takes the drills of one side
    feeder = None
    for b in bands:
        start = (b["end"][0] + 1, b["end"][1])
        n1 = len(p.entities)
        if feeder is None:
            p.held.difference_update(held)
            p.route(start, target, last=last)
            if then:
                then(p)
            feeder = [t for t, i in p.tiles.items() if i >= n1 and layout.base(p.entities[i]["item"]) in
                      ("transport-belt", "underground-belt")]
        else:
            laid = join(p, start, feeder)
            if laid is None:
                p.problems.append(f"{name}: band y={b['by']} found no way into the feeder")
                continue
            feeder += laid
        retier(p, n1, feeder_item)
    # Power: the bands' pole rows to each other, the first band to the plant's poles.
    firsts = [b["poles"][0] for b in bands]
    for a, c in zip(firsts, firsts[1:]):
        p.wire(a, c)
    home = nearest_island_pole(p, firsts[0])
    if home:
        p.wire(firsts[0], home)
    else:
        p.problems.append(f"{name}: no island pole of {ISLAND_POLE_PLANS} to wire to")
    return {"name": name, "drills": sum(len(b["drills"]) for b in bands), "bands": len(bands),
            "rate": total, "feeder": feeder_item, "box": box}


def new_drill_cap(old_drills, boilers, rate, lane=LANE["fast-transport-belt"], export_belt="transport-belt"):
    """New drills worth building: the trunk's free lane, and no more surplus than the export takes."""
    west = min(old_drills * rate, lane)
    room = min(lane, 2 * LANE[export_belt] + boilers * BOILER - west)
    return max(0, int(room // rate + 1e-9))


def upgrade_chain(p, chain, item="fast-transport-belt"):
    """The given belt pieces of other plans in the faster tier, on the same tiles, the same way."""
    ug = {"fast-transport-belt": "fast-underground-belt", "express-transport-belt": "express-underground-belt"}[item]
    n = 0
    for t, e in chain:
        want = item if layout.base(e["item"]) == "transport-belt" else ug
        if layout.rank(e["item"]) >= layout.rank(want):
            continue
        extra = {"dir": e.get("dir", "north"), "replace": True}
        if e.get("ug"):
            extra["ug"] = e["ug"]
        if p.add(want, *t, **extra):
            n += 1
    return n


def count(names, item, plans_dir=None):
    plans_dir = plans_dir or layout.PLANS
    n = 0
    for name in names:
        path = plans_dir / f"{name}.json"
        if path.exists():
            n += sum(1 for e in json.loads(path.read_text(encoding="utf-8"))["entities"] if e["item"] == item)
    return n


def generate():
    others = {q.stem for q in layout.PLANS.glob("*.json") if not q.stem.startswith("coal-2") and q.stem != NAME}
    p = Plan(NAME, "", reserve=others)
    rate = drill_rate(productivity_levels(p.world))
    old = count(OLD_DRILL_PLANS, "electric-mining-drill")
    boilers = count(BOILER_PLANS, "boiler")
    # Phase 0: the trunk in fast belts (it carries both lanes from here on).
    p.phase = 0
    belts = belt_tiles(TRUNK_PLANS)
    chain = trace(belts, TRUNK_HEAD)
    trunk = [(t, e) for t, e in chain if e["_plan"] != EXPORT]
    if not trunk or len(trunk) < 50:
        p.problems.append(f"the NW trunk from {TRUNK_HEAD} is {len(trunk)} pieces long: is coal-nw-1 there?")
    upgraded = upgrade_chain(p, trunk)
    end = trunk[-1][0] if trunk else None
    # Phase 1..: the new drills, the north patch first (its feeder needs the tiles round (-387,-413)).
    hold = {NORTH_IN, *NORTH_UG, SOUTH_IN, (SOUTH_IN[0], SOUTH_IN[1] + 1)}
    p.held.update(hold)
    regions = []
    patches = coal_patches(p.world)
    south = next((t for t in patches if TRUNK_HEAD[0] - 40 <= bbox(t)[2] <= TRUNK_HEAD[0] + 5
                  and bbox(t)[1] > -430), None)
    north = [t for t in patches if t is not south and len(t) >= 60]

    def dive(p):
        p.held.difference_update(NORTH_UG)
        (ax, ay), (bx, by) = NORTH_UG
        p.add("underground-belt", ax, ay, dir="east", ug="input")
        p.add("underground-belt", bx, by, dir="east", ug="output")
    # What fits: the south patch's free coal first (short feeder), the north patch up to the cap.
    cap = new_drill_cap(old, boilers, rate)
    found = {"south": pack(p, bbox(south)) if south else [], "north": pack(p, bbox(north[0])) if north else []}
    found = {k: [b for b in v if b["drills"]] for k, v in found.items()}
    fits = {k: sum(len(b["drills"]) for b in v) for k, v in found.items()}
    s_bands = choose(found["south"], SOUTH_IN, cap)
    n_bands = choose(found["north"], NORTH_IN, cap - sum(len(b["drills"]) for b in s_bands))
    if north:
        p.phase = 10
        regions.append(region(p, "north", n_bands, rate, NORTH_IN, "east", then=dive, held={NORTH_IN},
                              box=bbox(north[0])))
    if south:
        p.phase = 30
        regions.append(region(p, "south", s_bands, rate, SOUTH_IN, "west",
                              held={SOUTH_IN, (SOUTH_IN[0], SOUTH_IN[1] + 1)}, box=bbox(south)))
    for r in regions:
        r["fits"] = fits.get(r["name"], 0)
    p.held.difference_update(hold)
    new = sum(r["drills"] for r in regions)
    f = flow(old, new, boilers, rate)
    # The export: faster only when the surplus needs it.
    export_up = 0
    if f["surplus"] > 2 * LANE["transport-belt"] + 1e-6 and end:
        p.phase = 50
        ex = trace(belts | belt_tiles([EXPORT]), end)
        export_up = upgrade_chain(p, [(t, e) for t, e in ex if e["_plan"] == EXPORT])
        f = flow(old, new, boilers, rate, export_belt="fast-transport-belt")
    from .outposts import gate_problems
    gate_problems(p)
    p.drills = new
    p.numbers = {"rate": rate, "old_drills": old, "new_drills": new, "boilers": boilers, "trunk_upgraded": upgraded,
                 "export_upgraded": export_up, "regions": regions, "cap": cap,
                 "patches": [{"box": bbox(t), "tiles": len(t), "coal": sum(p.world.ore[c][1] for c in t)}
                             for t in patches if len(t) >= 60], **f}
    p.description = describe(p.numbers)
    return p


def describe(n):
    parts = ", ".join(f"{r['name']} {r['drills']} drills / {r['bands']} bands" for r in n["regions"] if r.get("drills"))
    return (f"North-west coal, densified: the trunk from the collector's head (-388,-369) past the 33 boilers in "
            f"fast belts ({n['trunk_upgraded']} pieces upgraded in place) and {n['new_drills']} new electric drills "
            f"({parts}) whose coal takes the trunk's empty lane. The old bands' lane: {n['west']:.0f}/min "
            f"(was 450 on yellow), the new lane {n['east']:.0f}/min; the boilers burn {n['burnt']:.0f}/min "
            f"({n['mw_local']:.1f} MW), {n['export']:.0f}/min flows on into coal-nw-export. agent/coalnw.py")


def report(p, cost=None):
    n = p.numbers
    print(f"drill {n['rate']:.0f} coal/min (mining productivity); old drills {n['old_drills']}, new {n['new_drills']}, "
          f"boilers {n['boilers']}")
    for r in n["regions"]:
        if r.get("drills"):
            print(f"  {r['name']:8} box {r['box']}: {r['drills']} drills in {r['bands']} bands = {r['rate']:.0f}/min "
                  f"({r['fits']} fit), feeder {r['feeder']}")
    print(f"new drills worth building: {n['cap']} (the trunk's free lane and the export's room)")
    for q in n["patches"]:
        print(f"  patch {q['box']}: {q['tiles']} tiles, {q['coal']:,} coal")
    print(f"trunk lanes: old bands {n['west']:.0f} + new {n['east']:.0f} = {n['trunk']:.0f}/min "
          f"(mined at most {n['mined_max']:.0f}, {n['blocked']:.0f} held back by the lanes; "
          f"the new lane is full at {n['new_useful']:.0f} drills)")
    print(f"boilers burn {n['burnt']:.0f}/min = {n['boilers_fed']:.1f} boilers = {n['mw_local']:.1f} MW; "
          f"export {n['export']:.0f}/min (= {n['mw_export']:.1f} MW at boilers elsewhere); "
          f"surplus {n['surplus']:.0f}")
    print(f"trunk pieces upgraded {n['trunk_upgraded']}, export pieces upgraded {n['export_upgraded']}")
    if cost:
        print("raw cost: " + ", ".join(f"{k} {v:,.0f}" for k, v in sorted(cost.items(), key=lambda kv: -kv[1])))


def main():
    args = sys.argv[1:]
    quiet = "-q" in args
    args = [a for a in args if a != "-q"]
    if args and args[0] == "check":
        from .oil import check
        sys.exit(1 if check([NAME]) else 0)
    p = generate()
    cost = raw_cost(p.bill(), recipe_table(p.world))
    if p.problems:
        print(p.draw() if len(p.entities) < 2000 else f"({len(p.entities)} entities)")
        report(p, cost)
        raise SystemExit(f"{NAME}: cannot lay this out:\n  " + "\n  ".join(p.problems))
    if args and args[0] == "numbers":
        report(p, cost)
        return
    if not quiet:
        print(p.draw())
    path = p.save(coalnw={ "numbers": {k: v for k, v in p.numbers.items() if k != "regions"},
                     "regions": p.numbers["regions"]})
    print(path, len(p.entities), "entities", p.bill())
    report(p, cost)
    for w in getattr(p, "warnings", []):
        print(f"  WARNING: {w}; take it down: bin/build scrap X1 Y1 X2 Y2 around it")


if __name__ == "__main__":
    main()
