"""Steel at scale: how much, where it comes from, and the units that make it (docs/steel.md).

  bin/steel status               steel share of the iron demand, target, what stands and is planned
  bin/steel tap [--dry]          plans/steel-tap.json: builders' steel depot on east-iron-1's steel trunk
  bin/steel column [--dry]       plans/steel-3.json: a steel column fed by the plates x-chain-01's depot
                                 lets through, coal from the east trunk, steel to a local depot and on
                                 into the steel trunk (lane 41)
  bin/steel block PLAN [--tier T] [--lanes K] [--dry]
                                 plans/steel-x-NN.json: steel lanes after the last lanes of the expand
                                 array in plans/PLAN.json (their plates and coal belts go straight on),
                                 as many as keep steel lanes at steel's share of all iron lanes
  bin/steel check [PLAN...]      agent.oil.check of the steel plans

No fixed sizes. Every count is derived from the game's recipes (expand.Game), the plans and
the census:
  - share  = steel's part of the iron the factory still has to build (plans not standing,
             in iron plates, steel counted as 5 plates) and of the running flow (census);
  - target = share x iron income x growth (config/plan-graph.json budget) / 5 plates a steel;
  - furnaces of a unit = the plates that reach it / plates a furnace takes;
  - depot chests = the steel the unbuilt plans still need / what one chest holds, and at
    least enough fast inserters for the unit's steel a minute (expand.json supply margin).
Nothing here calls the game.
"""
import json
import math
import sys

from . import expand, extent
from .layout import PLANS, STEP, Plan

STEEL = "steel-plate"
PLATE = "iron-plate"
STACK = 100                  # steel and iron plates stack to 100 (game data)
CHEST_SLOTS = 32             # an iron chest (game data)
LEAVES = {"iron-plate", "copper-plate", "steel-plate", "stone-brick", "stone", "coal", "wood",
          "plastic-bar", "sulfur", "battery", "iron-ore", "copper-ore"}
TIERS_BY_COST = ("stone-furnace", "steel-furnace", "electric-furnace")

# The standing things the stage-1 units hang on (named by plan, the tiles read from the plan).
EAST = "east-iron-1"         # its steel trunk runs west on y = -26, north on x = 75 to lane 41
CHAIN = "x-chain-01"         # its plates pass 16 depot chests and end; the column takes them on


def graph():
    return json.loads((expand.ROOT / "config" / "plan-graph.json").read_text(encoding="utf-8"))


def growth():
    return float(graph().get("budget", {}).get("growth", 1.0))


def plan_data(name):
    q = PLANS / f"{name}.json"
    return json.loads(q.read_text(encoding="utf-8")) if q.exists() else None


# ---------------------------------------------------------------- how much

def plates_of(g, bill):
    """{item: n} -> {leaf: n}: recipes walked down to plates (steel stays steel)."""
    out = {}

    def walk(item, n, depth=0):
        r = g.recipes.get(item)
        if item in LEAVES or not r or item not in r["out"] or depth > 12:
            out[item] = out.get(item, 0) + n
            return
        for i, a in r["in"].items():
            walk(i, a * n / r["out"][item], depth + 1)

    for item, n in bill.items():
        walk(item, n)
    return out


def unbuilt_bill(world=None):
    """{item: count} of every plan entity that does not stand yet (its top-left tile)."""
    from .world import World
    w = world or World()
    bill = {}
    for q in sorted(PLANS.glob("*.json")):
        try:
            ents = json.loads(q.read_text(encoding="utf-8")).get("entities") or []
        except ValueError:
            continue
        for e in ents:
            item = e.get("item")
            if not item or item in ("rail", "locomotive", "cargo-wagon", "fluid-wagon"):
                continue
            try:
                wd, ht = Plan.size(None, item, e.get("dir", "north"))
            except ValueError:
                continue
            t = (round(e["x"] - wd / 2), round(e["y"] - ht / 2))
            if w.solid.get(t) != item:
                bill[item] = bill.get(item, 0) + 1
    return bill


def demand(g=None, world=None, income=None, used=None):
    """Steel's share of the iron demand and the steel target a minute.
    income/used: {item: per minute} (default: runtime/census.json via agent.extent)."""
    g = g or expand.Game()
    leaves = plates_of(g, unbuilt_bill(world))
    steel_bill, iron_bill = leaves.get(STEEL, 0), leaves.get(PLATE, 0)
    ratio = g.ore_per(STEEL)                         # plates a steel plate (5)
    bill_share = steel_bill * ratio / max(1.0, iron_bill + steel_bill * ratio)
    income = income if income is not None else extent.income()
    if used is None:
        try:
            stats = json.loads(extent.CENSUS.read_text(encoding="utf-8")).get("stats") or {}
            used = {k: (v or {}).get("used", 0) for k, v in stats.items()}
        except (OSError, ValueError):
            used = {}
    flow_share = used.get(STEEL, 0) * ratio / max(1.0, used.get(PLATE, 0) + used.get(STEEL, 0) * ratio)
    share = max(bill_share, flow_share)
    iron = income.get(PLATE, 0)
    target = share * iron * growth() / ratio
    return {"share": round(share, 3), "bill_share": round(bill_share, 3), "flow_share": round(flow_share, 3),
            "steel_bill": round(steel_bill), "iron_bill": round(iron_bill), "iron_income": round(iron),
            "steel_income": round(income.get(STEEL, 0)), "growth": growth(), "target": round(target),
            "plates_for_target": round(target * ratio)}


def furnaces_for(g, plates, tier):
    """Furnaces that turn `plates` a minute into steel (even: furnaces come in pairs)."""
    n = math.ceil(plates / (g.furnace(tier, STEEL) * g.ore_per(STEEL)))
    return n + n % 2


def depot_chests(g, steel_per_min, steel_bill, bar):
    """Chests: hold what the unbuilt plans still need, and take the unit's steel a minute."""
    cfg = expand.config()["supply"]
    hold = math.ceil(steel_bill / (bar * STACK))
    take = math.ceil(steel_per_min * cfg["margin"] / g.inserter("fast-inserter"))
    return max(1, min(cfg["chests_max"], max(hold, take)))


# ---------------------------------------------------------------- stage 1a: the tap

def trunk_path(plan_name, start):
    """Belt tiles of a plan followed from `start` with the flow: [(tile, dir)]."""
    d = plan_data(plan_name)
    belts = {(math.floor(e["x"]), math.floor(e["y"])): e for e in d["entities"]
             if "belt" in e["item"] or "splitter" in e["item"]}
    out, t, seen = [], tuple(start), set()
    while t in belts and t not in seen:
        seen.add(t)
        e = belts[t]
        direction = e.get("dir", "north")
        out.append((t, direction))
        dx, dy = STEP[direction]
        if e["item"].endswith("underground-belt") and e.get("ug") == "input":
            for j in range(1, 10):
                u = (t[0] + dx * j, t[1] + dy * j)
                if u in belts and belts[u]["item"].endswith("underground-belt"):
                    t = u
                    break
        t = (t[0] + dx, t[1] + dy)
    return out


def longest_run(path):
    """The longest straight piece of a path: (first tile, direction, length)."""
    best, i = (None, None, 0), 0
    while i < len(path):
        j = i
        while j + 1 < len(path) and path[j + 1][1] == path[i][1] and \
                path[j + 1][0] == (path[j][0][0] + STEP[path[i][1]][0], path[j][0][1] + STEP[path[i][1]][1]):
            j += 1
        if j - i + 1 > best[2]:
            best = (path[i][0], path[i][1], j - i + 1)
        i = j + 1
    return best


def steel_gate(name):
    """Where a plan's steel enters lane 41: the first tile of its steel trunk west of its row
    (east-iron-1: interfaces.json 'steel-east' at (41,-66); the trunk starts at the gate)."""
    from . import outposts
    return (outposts.GATE_X - 1, outposts.STEEL_Y)


def tap_plan(name="steel-tap", g=None, dry=False, quiet=False, bill=None):
    """Builders' steel depot on the standing steel trunk of east-iron-1, before it joins lane 41:
    what the chests do not take runs on into the lane."""
    g = g or expand.Game()
    lc = expand.config()["link"]
    p = Plan(name, "")
    path = trunk_path(EAST, steel_gate(EAST))
    start, direction, length = longest_run(path)
    if not start:
        p.problems.append(f"{EAST}: no steel trunk west of its gate")
        return p, None
    gives = (graph()["plans"].get(EAST, {}).get("gives") or {}).get(STEEL, 0)
    steel_bill = (bill if bill is not None else demand(g)["steel_bill"])
    k = depot_chests(g, gives, steel_bill, lc["bar"])
    best = None
    for sides in ((("west",), ("east",)) if direction in ("north", "south") else (("north",), ("south",))):
        q = Plan(name, "")
        t = expand.tap(q, g, start, direction, k, STEEL, lc["bar"], sides=sides)
        if not q.problems and (best is None or len(t["depots"]) > len(best[1]["depots"])):
            best = (q, t)
    if not best or not best[1]["depots"]:
        p.problems.append(f"no free side along the steel trunk from {start} going {direction}")
        return p, None
    p, t = best
    home = None
    if t["pole"]:
        standing = [q for q, nme in p.world.solid.items() if nme in ("small-electric-pole", "medium-electric-pole")]
        home = min(standing, key=lambda q: math.dist(q, t["pole"]), default=None)
        if home and math.dist(home, t["pole"]) <= lc["grid_reach"]:
            p.wire(home, t["pole"])
        else:
            p.problems.append(f"no standing pole within {lc['grid_reach']} tiles of {t['pole']}")
    p.depots = t["depots"]
    cap = len(t["depots"]) * lc["bar"] * STACK
    info = {"kind": "steel-tap", "item": STEEL, "at": list(start), "dir": direction, "chests": len(t["depots"]),
            "bar": lc["bar"], "holds": cap, "depot_intake": t["intake"], "trunk_gives": gives,
            "steel_bill": steel_bill, "needs": [EAST], "gives": {}}
    p.description = (f"Builders' steel depot on {EAST}'s steel trunk at {tuple(start)} going {direction}: "
                     f"{len(t['depots'])} iron chests ({lc['bar']} stacks, {cap} steel in all, for the {steel_bill} steel "
                     f"the unbuilt plans need) filled by fast inserters ({t['intake']}/min at most) from the "
                     f"{gives}/min of steel the east furnaces make; the rest runs on into lane 41. agent/steel.py")
    return p, expand.finish(p, g, info, dry, quiet)


# ---------------------------------------------------------------- stage 1b: a column on a plate belt

def coal_take(p, g, near, takers_need):
    """Coal off east-iron-1's trunk (coal row y = -28, flowing east): a fast inserter on the
    pole row (y = -29) drops onto an underground belt at y = -30 that dives south under the
    trunk and comes out at y = -25. Returns (coal tile south of the trunk, inserter tile)."""
    from . import outposts
    py, cy = outposts.POLE_Y, outposts.COAL_Y
    top, bottom = py - 1, outposts.STEEL_Y + 1
    for dx in sorted(range(-60, 61), key=abs):
        x = near[0] + dx
        if x <= outposts.GATE_X + 1:
            continue
        tiles = [(x, py), (x, top), (x, bottom), (x, bottom + 1)]
        if all(p._can(*t) for t in tiles) and p.reserved.get((x, cy), ("", ""))[0] == EAST:
            p.add("fast-inserter", x, py, drop="north")
            p.add("underground-belt", x, top, dir="south", ug="input")
            p.add("underground-belt", x, bottom, dir="south", ug="output")
            for ex in (x - 1, x + 1):
                if p.add("small-electric-pole", ex, top, optional=True):
                    break
            return (x, bottom + 1), (x, py)
    p.problems.append(f"no free tile on the pole row near x={near[0]} to take coal off the trunk")
    return None, None


def trunk_coal(g):
    """Coal a minute the burners on east-iron-1's coal trunk take at full work: east-iron-1's
    furnaces and every plan that continues its coal belt (x-chain-01 and the fuel units after it)."""
    total = sum(1 for e in plan_data(EAST)["entities"] if e["item"] in ("stone-furnace", "steel-furnace")) * g.coal("stone-furnace")
    for q in sorted(PLANS.glob("*.json")):
        if q.stem in (EAST, "steel-3"):
            continue
        x = (json.loads(q.read_text(encoding="utf-8")).get("x") or {})
        if x.get("kind") in ("chain", "fuel") and (x.get("kind") == "chain" or x.get("source") == CHAIN or
                                                   CHAIN in (x.get("needs") or [])):
            total += x.get("coal_per_min") or 0
    return total


def trunk_takers(g, burn):
    """The inserters that put coal-1's coal on the east trunk (east-iron-1's two at COAL_TAP),
    as fast inserters, while enough; a problem is reported by the caller when they are not."""
    from . import outposts
    tiles = [(outposts.COAL_TAP[0], outposts.COAL_TAP[1] + k, "east") for k in (0, 1)]
    if burn > len(tiles) * g.inserter("fast-inserter"):
        raise SystemExit(f"the east coal trunk would carry {burn:.0f}/min: more than {len(tiles)} fast inserters at "
                         f"{outposts.COAL_TAP} take off coal-1's belt; a second coal source is needed")
    return tiles


def column_plan(name="steel-3", g=None, source=CHAIN, tier="stone-furnace", dry=False, quiet=False, bill=None):
    """A steel column (expand.smelt geometry, so `bin/expand upgrade` turns it into steel or
    electric furnaces in place) fed by the plates that pass `source`'s depot, coal from the
    east trunk, steel into a local depot and on into east-iron-1's steel trunk."""
    from . import outposts
    g = g or expand.Game()
    src = plan_data(source)
    if not src:
        raise SystemExit(f"{source}: no plan")
    x = src.get("x") or {}
    plates = (x.get("gives") or {}).get(PLATE, 0)
    head, out_dir = tuple(x["plates_next"]), (x.get("smelt") or {}).get("out_dir", "west")
    n = furnaces_for(g, plates, tier)
    rows = 2
    per_row = n // rows
    width, height = 3 * per_row + 6, 22
    p = Plan(name, "")
    # the column on the free ground nearest the plate belt's end, south of the trunk
    site = expand.find_site(p, width, height, (head[0] - width // 2, head[1] + height // 2 + 14), 120, step=3, wild=0.08)
    if not site:
        p.problems.append(f"no free {width}x{height} ground near {head}")
        return p, None
    x0, y0 = site[0] + 3, site[1] + 1
    p.phase = 0
    s = expand.smelt(p, g, x0, y0, per_row, rows, tier, "west")
    # power: the nearest standing pole
    home = expand.nearest_pole(p, *s["pole"])
    if home:
        p.wire(home, tuple(s["pole"]))
    # steel out: local depot along the steel belt, then on to the steel trunk
    lc = expand.config()["supply"]
    steel = n * g.furnace(tier, STEEL)
    steel_bill = bill if bill is not None else demand(g)["steel_bill"]
    k = depot_chests(g, steel, steel_bill, lc["bar"])
    dep = expand.supply(p, g, tuple(s["plates_out"]), s["out_dir"], k, STEEL, lc["bar"])
    p.depots = dep["depots"]
    p.wire(tuple(s["pole"]), tuple(dep["pole"]))
    p.phase = 1
    # plates: from the end of the source's depot belt to the column's input head
    p.route(head, tuple(s["ore_in"]), last=s["into"])
    # coal: off the trunk, under it, to the coal head
    ctile, ins = coal_take(p, g, s["coal_in"], n * g.coal(tier))
    if ctile:
        p.route(ctile, tuple(s["coal_in"]), last=s["into"])
    # the trunk's coal takers at coal-1 carry what every burner on the trunk burns
    burn = trunk_coal(g) + n * g.coal(tier)
    takers = trunk_takers(g, burn)
    for tx, ty, drop in takers:
        p.add("fast-inserter", tx, ty, drop=drop, replace=True)
    # overflow: the steel belt goes on and side-loads the steel trunk from the south
    nx, ny = dep["next"]
    join = None
    for dx in sorted(range(-40, 41), key=abs):
        t = (nx + dx, outposts.STEEL_Y + 1)
        if p._can(*t) and p.reserved.get((t[0], outposts.STEEL_Y), ("", ""))[0] == EAST and \
                p.reserved_dir.get((t[0], outposts.STEEL_Y), ("",))[0] == "west":
            join = t
            break
    if join:
        p.route((nx, ny), join, last="north")
    else:
        p.problems.append("no free tile south of the steel trunk to join it")
    rate = min(plates / g.ore_per(STEEL), steel)
    coal = round(n * g.coal(tier), 1)
    info = {"kind": "steel-column", "item": STEEL, "source": source, "plates_in": plates, "head": list(head),
            "smelt": s, "furnaces": n, "tier": tier, "coal_per_min": coal, "coal_take": list(ins) if ins else None,
            "trunk_coal_per_min": round(burn, 1), "takers": [list(t) for t in takers],
            "depot_chests": len(p.depots), "steel_next": list(join) if join else None,
            "gives": {STEEL: round(rate)}, "uses": {PLATE: round(rate * g.ore_per(STEEL))},
            "needs": [source, EAST], "fuel_source": "belt", "limit": "plates from " + source}
    p.description = (f"Steel column: {n} {tier} at ({x0},{y0}) on the {plates} iron plates/min that pass {source}'s depot "
                     f"(belt end {head}) = +{rate:.0f} steel/min; coal {coal}/min by a fast inserter off {EAST}'s coal trunk at "
                     f"{tuple(ins) if ins else '-'}; steel into {len(p.depots)} depot chests, the rest into {EAST}'s steel trunk "
                     f"at {join} (lane 41). Upgrade in place: bin/expand upgrade {name} steel-furnace. agent/steel.py")
    from .pyfeed import taps_into   # pyfeed's taps survive a regeneration
    for tl, d, prio in taps_into(name):
        p.entities, msgs = expand.splice(p.entities, tl, d, prio, tiles=p.tiles)
        if msgs:
            p.problems.append(f"the tap at {tl} for agent/pyfeed.py no longer fits: " + "; ".join(msgs))
    return p, expand.finish(p, g, info, dry, quiet)


# ---------------------------------------------------------------- stage 2: a block beside an array

def coal_next(p, coal_in, into):
    """The tile after the end of the coal belt that starts at coal_in + 1 going `into`."""
    dx, dy = STEP[into]
    t = (coal_in[0] + dx, coal_in[1] + dy)
    while t in p.tiles and "belt" in p.entities[p.tiles[t]]["item"]:
        t = (t[0] + dx, t[1] + dy)
    return t


def steel_lane(p, g, lane, tier, belt="transport-belt", depot=0, bar=8):
    """One steel lane continuing an array lane (expand.array geometry, rows from the lane's
    top r: r coal, r+1 plates in, r+2 inserters, r+3..4 furnaces, r+5 out, r+6 steel).
    The array's coal belt (row r) goes straight on; its plates (row r+6, after its depot) take
    one tile on, turn up to row r+1 and run into the furnaces. Returns the lane's ports."""
    into = lane["into"]
    dx = STEP[into][0]
    M = (lambda v: v) if dx > 0 else (lambda v: -v)          # distance along the flow
    r = lane["coal_in"][1]
    px, py = lane["plates_next"]
    plates = lane["plates_per_min"]
    n = furnaces_for(g, plates, tier)
    units = n // 2
    # coal: from the end of the array lane's coal belt to the jog column
    c0 = coal_next(p, lane["coal_in"], into)
    jx = px + dx                                       # the jog column
    fx0 = jx + dx                                      # first furnace column
    xe = fx0 + dx * (5 * units - 1)
    p.belt([(c0[0], r), (xe, r)], item=belt)
    # plates: on one tile, up to row r+1, along the furnaces
    p.belt([(px, py), (jx, py), (jx, r + 1), (xe, r + 1)], item=belt)
    for u in range(units):
        ux = fx0 + dx * 5 * u
        for k in (0, 2):
            fx = ux + dx * k
            fl = fx if dx > 0 else fx - 1                # furnaces are 2 wide: top-left tile
            p.add(tier, fl, r + 3)
            p.add("inserter", fx, r + 2, drop="south")
            p.add("long-handed-inserter", fx + dx, r + 2, drop="south")
            p.add("inserter", fx, r + 5, drop="south")
        for k in (2, 5):
            p.add("small-electric-pole", ux + dx * 4, r + k)
    for k in (2, 5):
        p.add("small-electric-pole", jx - dx, r + k, optional=True)
    p.belt([(fx0, r + 6), (xe + dx, r + 6)], item=belt)
    out = {"steel_next": [xe + 2 * dx, r + 6], "into": into, "furnaces": n, "plates_in": plates,
           "steel_per_min": round(min(plates / g.ore_per(STEEL), n * g.furnace(tier, STEEL))),
           "coal_per_min": round(n * g.coal(tier), 1), "pole": [jx - dx, r + 2]}
    if depot:
        dep = expand.supply(p, g, (xe + 2 * dx, r + 6), into, depot, STEEL, bar, belt, sides=("north",))
        out["depots"], out["steel_next"] = dep["depots"], dep["next"]
    return out


def lanes_due(share, array_lanes, iron_lanes, steel_lanes):
    """Steel lanes the next array should get so that steel lanes stay `share` of the iron lanes
    (all arrays so far plus this one): never fewer than none, never more than the array has."""
    want = round(share * (iron_lanes + array_lanes)) - steel_lanes
    return max(0, min(array_lanes, want))


def lane_counts():
    """(iron array lanes in x- plans, steel lanes in steel-x plans) from plans/."""
    iron = steel = 0
    for q in PLANS.glob("*.json"):
        x = (json.loads(q.read_text(encoding="utf-8")).get("x") or {})
        if x.get("kind") == "steel-block":
            steel += len(x.get("lanes") or [])
        elif (x.get("array") or {}).get("lanes") and x.get("item") == PLATE:
            iron += len(x["array"]["lanes"])
    return iron, steel


def block_plan(array_plan, name=None, g=None, tier=None, lanes_n=None, share=None, dry=False, quiet=False):
    """plans/steel-x-NN.json: steel lanes after the last lanes of the array in plans/ARRAY.json,
    as many as keep steel at its share of the iron (demand()), or `lanes_n`."""
    g = g or expand.Game()
    src = plan_data(array_plan)
    arr = ((src or {}).get("x") or {}).get("array")
    if not arr:
        raise SystemExit(f"{array_plan}: no expand array in the plan (x.array)")
    if lanes_n is None:
        share = demand(g)["share"] if share is None else share
        iron, done = lane_counts()
        lanes_n = lanes_due(share, len(arr["lanes"]), iron - (len(arr["lanes"]) if (src.get("x") or {}).get("item") == PLATE else 0), done)
    if not lanes_n:
        raise SystemExit(f"{array_plan}: steel already has its share of the iron lanes (no lane due)")
    tier = tier or [t for t in TIERS_BY_COST if t == "stone-furnace" or g.researched(expand.TIER_TECH[t])][-1]
    if name is None:
        k = 1
        while (PLANS / f"steel-x-{k:02d}.json").exists():
            k += 1
        name = f"steel-x-{k:02d}"
    # the array's own entities are its reserved ground; lay them into a scratch plan so that the
    # coal belt's end can be followed (they are not saved in ours)
    p = Plan(name, "", reserve={q.stem for q in PLANS.glob("*.json")} - {array_plan})
    for e in src["entities"]:
        wd, ht = p.size(e["item"], e.get("dir", "north"))
        t = (round(e["x"] - wd / 2), round(e["y"] - ht / 2))
        for i in range(wd):
            for j in range(ht):
                p.tiles[(t[0] + i, t[1] + j)] = len(p.entities)
        p.entities.append(e)
        p.order.append(-1)
    own = len(p.entities)
    lanes = []
    belt = arr.get("plate_belt") or "transport-belt"
    for lane in arr["lanes"][-lanes_n:]:
        lanes.append(steel_lane(p, g, lane, tier, belt))
    p.entities, p.order = p.entities[own:], p.order[own:]
    p.tiles = {t: i - own for t, i in p.tiles.items() if i >= own}
    if lanes:
        p.wire(tuple(arr["lanes"][-lanes_n]["pole"]), tuple(lanes[0]["pole"]))
    for a, b in zip(lanes, lanes[1:]):
        p.wire(tuple(a["pole"]), tuple(b["pole"]))
    steel = sum(l["steel_per_min"] for l in lanes)
    info = {"kind": "steel-block", "item": STEEL, "array_plan": array_plan, "tier": tier, "lanes": lanes,
            "gives": {STEEL: steel}, "uses": {PLATE: steel * g.ore_per(STEEL)}, "needs": [array_plan], "smelt": {"tier": tier},
            "tech": [t for t in (expand.TIER_TECH.get(tier),) if t], "fuel_source": "belt" if g.coal(tier) else "electric"}
    p.description = (f"Steel block after {array_plan}: {len(lanes)} lanes of {lanes[0]['furnaces'] if lanes else 0} {tier} "
                     f"taking the array's plates and coal straight on = {steel} steel/min; steel leaves east from "
                     f"{[l['steel_next'] for l in lanes]}. agent/steel.py")
    return p, expand.finish(p, g, info, dry, quiet)


# ---------------------------------------------------------------- command line

STEEL_PLANS = ("steel-1", "steel-2", "steel-tap", "steel-3")


def status():
    g = expand.Game()
    d = demand(g)
    print(f"steel share of the iron demand {d['share']:.0%} (bill {d['bill_share']:.0%} of {d['iron_bill']:,} plates + "
          f"{d['steel_bill']:,} steel unbuilt; flow {d['flow_share']:.0%})")
    print(f"iron income {d['iron_income']}/min x share x growth {d['growth']} / 5 = target {d['target']} steel/min "
          f"({d['plates_for_target']} plates/min); made now {d['steel_income']}/min")
    pg = graph()["plans"]
    total = 0
    for q in sorted(PLANS.glob("*.json")):
        gv = (pg.get(q.stem, {}).get("gives") or {}).get(STEEL)
        if gv:
            total += gv
            print(f"  {q.stem:18} {gv:5}/min")
    print(f"  planned in all     {total:5}/min of {d['target']} ({total / max(1, d['target']):.0%})")


def main():
    args = sys.argv[1:]
    dry, quiet = "--dry" in args, "-q" in args
    if not args:
        print(__doc__)
        return
    cmd = args[0]
    if cmd == "status":
        return status()
    if cmd == "check":
        from . import oil
        names = [a for a in args[1:] if not a.startswith("-")] or [n for n in STEEL_PLANS if (PLANS / f"{n}.json").exists()]
        sys.exit(1 if oil.check(names) else 0)
    tier = args[args.index("--tier") + 1] if "--tier" in args else None
    if cmd == "tap":
        p, info = tap_plan(dry=dry, quiet=quiet)
    elif cmd == "column":
        p, info = column_plan(tier=tier or "stone-furnace", dry=dry, quiet=quiet)
    elif cmd == "block":
        n = int(args[args.index("--lanes") + 1]) if "--lanes" in args else None
        p, info = block_plan(args[1], tier=tier, lanes_n=n, dry=dry, quiet=quiet)
    else:
        raise SystemExit(__doc__)
    if not info:
        print(p.draw())
        raise SystemExit(f"{p.name}: cannot lay this out:\n  " + "\n  ".join(p.problems[:20]))
    if not quiet:
        print(p.draw())
    print(expand.report(p.name, info))
    print(expand.graph_line(p.name, info))
    for d in getattr(p, "depots", None) or []:
        print("  depot:", json.dumps(d))
