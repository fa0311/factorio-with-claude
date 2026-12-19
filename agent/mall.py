"""Builder-supply malls: assemblers that make building items in bulk into depot chests (docs/mall.md).

  bin/mall demand              building items the queue still needs (build-queue + plans waiting
                               for research, less what stands), the mall's target rate for each
                               and who makes it
  bin/mall plan [--dry] [-q]   plans/mall-1.json (the first band, unchanged) and plans/mall-2.json
                               (more bands on the same bus, sized from `demand`)
  bin/mall feed [--dry] [-q]   plans/mall-feed.json: copper from x-copper-01's belt end to the
                               mall's copper gate, under the trunk and the rail corridor (iron:
                               x-east-trunk, agent/expand.py)
  bin/mall depots              the config/depots.json lines of every mall chest
  bin/mall rates               what each lane must carry for the targets, against what the
                               intermediate rows make

Nothing here talks to the game: plans/, config/, runtime/world.db, runtime/census.json,
runtime/ratio-cache.json and runtime/logs/director.log are read; plans/ is written.

The user's rule (2026-12-19): no fixed sizes. The mall's rates are the queue's needs per hour,
in proportion to each item's share of the queue, at the builders' measured rate times the
scheduler's `growth`; the iron they take is capped at the builders' share of the iron income
(config/plan-graph.json budget). Chests hold one hour of that rate. What stays fixed is game
physics (recipe times, inserter swings, belt and wire reach) and ground (where the bus runs).
"""
import json
import math
import sys
from collections import Counter

from .paths import ROOT

PLANS = ROOT / "plans"
CONFIG = ROOT / "config"
RUNTIME = ROOT / "runtime"

AM1, AM2 = "assembling-machine-1", "assembling-machine-2"
FE, CU, GEAR, CABLE, CHIP, STEEL = ("iron-plate", "copper-plate", "iron-gear-wheel", "copper-cable",
                                    "electronic-circuit", "steel-plate")
POLE = "small-electric-pole"

# --- ground (not sizes: where things stand) ------------------------------------------------
# Stage 1 (mall-1, built): its own little bus in the south of slot W (docs/scale.md), iron and
# copper from the gates at y = GATE_Y. Every machine of a chest row makes one item into its own
# chest; the chests are depots for the walking builders and become passive provider chests the
# day robots take over (bin/mall plan --logistic).
MALL_X, MALL_WEST = 150, 104
MALL_ROWS = [  # mall-1's chest band as built on 2026-12-19; only recipes may change (machines stand).
    # The last machine was a lab, which takes transport belts that no belt of this band carries
    # (bin/lint: consumer): it makes repair packs now, labs are a mall-2 unit (belt feeder).
    (["transport-belt", "transport-belt", "transport-belt", "inserter", "inserter", "assembling-machine-1",
      "electric-mining-drill", "iron-gear-wheel", "pipe", "firearm-magazine", "repair-pack"], None),
]
MALL_CHEST_INPUTS = {"N1": FE, "N2": GEAR, "S2": CHIP}
MALL_BAR = 4   # mall-1's chests as built (stacks)
# Stage 2 (mall-2): bands further north on the same bus. The band right north of mall-1 is kept
# free: the perimeter turrets of defense-ring-n/-ne stand on its rows (y -95..-93). West of
# MALL2_WEST stand oil-refinery-2 and a ring turret; north of the last band the pipe of
# oil2-ne-well (y = -140). So three bands of at most MALL2_WEST..row_east.
MALL2_SKIP = 1           # bands left free between mall-1 and mall-2
MALL2_BANDS = 3
MALL2_WEST = 119
# The four belts of a mall-2 row: every machine reaches all of them (pitch 5 or 9, see unit_row).
# Bus rule (layout.Bus): N1's lane west of N2's, S2's west of S1's.
MALL2_BELTS = {"N1": FE, "N2": GEAR, "S2": CU, "S1": CHIP}

# Feed. Iron comes from x-east-plant's second belt (plans/x-east-trunk.json, agent/expand.py: a
# fast belt west along the corridor to (150,-36), north into the iron gate (150,-37), priority
# over the v2 gate). Copper: x-copper-01's belt goes on past its depot chests (the chests are
# served first), east of the rocket block's ground (rocket-*, x 108..245, y -17..71), west along
# the south side of the trunk and under the trunk (y -28..-26; its pole row -29 is free between
# poles) and the rail corridor (scale.crossing) to the copper gate.
CU_START = (166, 149)         # x-copper-01's plates_next (its belt runs west and ends at 167)
CU_VIA = [(166, 120), (256, 120), (256, -14)]
TRUNK_UNDER = (-24, -29)      # copper dives south of the trunk, surfaces on the pole row
CU_GATE = MALL_X + 3

# --- game physics ----------------------------------------------------------------------------
TICKS_PER_MIN = 3600
STACK = {"transport-belt": 100, "underground-belt": 50, "splitter": 50, "inserter": 50,
         "long-handed-inserter": 50, "fast-inserter": 50, "pipe": 100, "pipe-to-ground": 50,
         "gun-turret": 10, "repair-pack": 100, "steam-engine": 10, "iron-chest": 50,
         "firearm-magazine": 200, "offshore-pump": 20, "electric-mining-drill": 50, "lab": 10,
         "assembling-machine-1": 50, "iron-gear-wheel": 100, "radar": 50}
CHEST_SLOTS = {"iron-chest": 32, "passive-provider-chest": 48}


# --- data -------------------------------------------------------------------------------------

def recipes():
    """{recipe: {"ingredients": [(item, n)], "products": [(item, n)], "seconds": s}} and the
    machine, inserter and force data, from runtime/ratio-cache.json (read from the game)."""
    data = json.loads((RUNTIME / "ratio-cache.json").read_text(encoding="utf-8"))["data"]
    rec = {}
    for name, r in data["recipes"].items():
        if r.get("hidden") or "barrel" in name:
            continue
        rec[name] = {"ingredients": [(i, n) for i, n, kind in r["ingredients"] if kind == "item"],
                     "fluids": [i for i, n, kind in r["ingredients"] if kind != "item"],
                     "products": [(i, n) for i, n, kind in r["products"] if kind == "item"],
                     "seconds": r["seconds"], "enabled": r.get("enabled", True),
                     "categories": r.get("categories", [])}
    return rec, data


def inserter_rate(data, item="inserter"):
    """Items a minute one inserter moves (hand size 1 + the force's bonus): one turn there and back."""
    ins = data["inserters"][item]
    hand = 1 + data.get("force", {}).get("inserter_stack", 0)
    return ins["rotation"] * TICKS_PER_MIN * hand


def craft_rate(rec, data, recipe, item, machine=AM2):
    """Items a minute one machine makes of `item` with `recipe`."""
    r = rec[recipe]
    made = sum(n for i, n in r["products"] if i == item)
    return made * 60 * data["machines"][machine]["speed"] / r["seconds"]


def queued_names():
    """The build queue and the plans that wait only for research (config/plan-graph.json)."""
    q = json.loads((CONFIG / "build-queue.json").read_text(encoding="utf-8"))
    if isinstance(q, dict):
        q = q.get("queue") or q.get("plans") or []
    names = [n if isinstance(n, str) else n.get("plan") for n in q]
    graph = json.loads((CONFIG / "plan-graph.json").read_text(encoding="utf-8"))["plans"]
    later = [n for n, g in graph.items() if g.get("tech") and not g.get("optional") and n not in names]
    return list(dict.fromkeys(names + later))


def plan_need(names, solid):
    """{item: n} the plans still need: entities not standing on their tile (any tier of the
    family counts as standing, as build.verify does) and what is put into them."""
    from .build import FAMILY
    need = Counter()
    for n in names:
        path = PLANS / f"{n}.json"
        if not path.exists() or n.startswith("mall"):
            continue
        for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
            here = solid.get((math.floor(e["x"]), math.floor(e["y"])))
            if here not in FAMILY.get(e["item"], {e["item"]}):
                need[e["item"]] += 1
                need.update(e.get("put") or {})
    return need


def build_rate():
    """Entities a minute the builders placed over the last half hour (bin/status)."""
    from .status import build_rate as measured
    return measured()


def budget():
    return json.loads((CONFIG / "plan-graph.json").read_text(encoding="utf-8")).get("budget", {})


# --- sizing (pure: tests call these with their own numbers) -------------------------------------

def plates(rec, item, n=1.0, stop=(FE, CU, STEEL)):
    """{plate: n} in n of `item`, through the recipes."""
    out, todo = Counter(), Counter({item: n})
    while todo:
        it, k = todo.popitem()
        if it in stop or it not in rec:
            out[it] += k
            continue
        r = rec[it]
        made = sum(a for i, a in r["products"] if i == it) or 1
        for ing, a in r["ingredients"]:
            todo[ing] += a * k / made
    return out


def targets(need, rate, growth, iron_cap, rec):
    """Items a minute the mall should make: each item's share of the queue, times the builders'
    rate times growth. If the iron that takes is above `iron_cap` (the builders' share of the
    iron income), every rate is scaled down alike. Returns ({item: per min}, scale)."""
    total = sum(need.values()) or 1
    want = {item: n / total * rate * growth for item, n in need.items()}
    iron = sum(plates(rec, item, r).get(FE, 0) for item, r in want.items())
    scale = min(1.0, iron_cap / iron) if iron and iron_cap else 1.0
    return {item: r * scale for item, r in want.items()}, scale


def unit_for(item, rec, belts, can=("crafting", "advanced-crafting")):
    """How a mall-2 machine makes `item` from the row's belts: (item, None) when every ingredient
    is on a belt, (item, feeder) when one ingredient is made by a feeder machine beside it from
    the belts, None when it cannot (steel, wood, fluids, an ingredient two steps away)."""
    def ok(r):
        return r and r["enabled"] and not r["fluids"] and set(r["categories"] or ["crafting"]) & set(can)

    r = rec.get(item)
    if not ok(r):
        return None
    on = set(belts.values())
    missing = [i for i, _ in r["ingredients"] if i not in on]
    if not missing:
        return (item, None)
    if len(missing) == 1:
        f = rec.get(missing[0])
        if ok(f) and all(i in on for i, _ in f["ingredients"]):
            return (item, missing[0])
    return None


def unit_rate(rec, data, item, feeder):
    """Items a minute one unit hands to its chest: the machine, its belt inserters (plain on
    the near belts, long-handed on the far ones), the feeder's hand-over and the chest inserter."""
    plain = inserter_rate(data)           # the slowest of the plain and long-handed inserters
    r = rec[item]
    made = sum(n for i, n in r["products"] if i == item)
    limits = [craft_rate(rec, data, item, item), plain]       # the chest's inserter: one item a swing
    for ing, n in r["ingredients"]:
        limits.append(plain / n * made)                       # one inserter per ingredient
        if ing == feeder:
            limits.append(craft_rate(rec, data, feeder, feeder) / n * made)
    return min(limits)


def choose(want, made_by_mall1, rec, data, belts, width, rows, single=5, pair=9):
    """Units for mall-2: items with a shortfall after mall-1, largest first, as many units as the
    rate needs, while the rows have room. Returns ([[(item, feeder)], ...] per row, left out)."""
    order = sorted(want, key=lambda i: -want[i])
    units, left = [], []
    for item in order:
        short = want[item] - made_by_mall1.get(item, 0)
        if short <= 0:
            continue
        u = unit_for(item, rec, belts)
        if not u:
            left.append((item, round(short, 2), "not from the belts"))
            continue
        n = math.ceil(short / unit_rate(rec, data, *u))
        units += [u] * n
    out, room = [[] for _ in range(rows)], [width] * rows
    for u in units:
        w = pair if u[1] else single
        k = next((k for k in range(rows) if room[k] >= w), None)
        if k is None:
            left.append((u[0], None, "no room"))
            continue
        out[k].append(u)
        room[k] -= w
    return out, left


def keep_order(rows, saved):
    """The saved band layout when it holds the same units (so a new demand count does not move
    standing machines); otherwise the new one."""
    norm = lambda rs: sorted(tuple(u) for r in rs for u in r)
    if saved and norm(saved) == norm(rows) and len(saved) <= len(rows):
        return [[tuple(u) for u in r] for r in saved] + [[] for _ in range(len(rows) - len(saved))]
    return rows


def saved_rows():
    try:
        return json.loads((PLANS / "mall-2.json").read_text(encoding="utf-8")).get("units")
    except (OSError, ValueError):
        return None


def bar_for(item, per_min, chest="iron-chest"):
    """Stacks a chest takes before its inserter stops: one hour of the item's target rate."""
    return max(1, min(CHEST_SLOTS[chest], math.ceil(per_min * 60 / STACK.get(item, 50))))


# --- layout -------------------------------------------------------------------------------------

def mall_row(bus, items, inputs, chest="iron-chest", bar=MALL_BAR, machine=AM2):
    """mall-1's band: one machine per item, each making its own item into a chest on the S1 row:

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
        p.add(POLE, mx + 2, y + 2)
        if "S2" in inputs:
            p.add("long-handed-inserter", mx, y + 6, drop="north")
        p.add("inserter", mx + 1, y + 6, drop="south")
        p.add(POLE, mx + 2, y + 6)
        p.add(chest, mx + 1, y + 7, bar=bar, role="mall")
        depots.append((item, (mx + 1.5, y + 7.5), (mx + 2.5, y + 7.5)))
    row = Row(p, x, 3 * n, {lane: (rows[lane], "in", item) for lane, item in inputs.items()})
    for lane, item in inputs.items():
        bus.tap(item, rows[lane], row, band=y)
    bus._poles(y)
    return y, depots


SLOT = {"N1": (0, 2, "inserter", "south"), "N2": (1, 2, "long-handed-inserter", "south"),
        "S1": (0, 6, "inserter", "north"), "S2": (1, 6, "long-handed-inserter", "north")}


def unit_row(bus, units, belts, rec, chest="iron-chest", bars=None, machine=AM2):
    """A mall-2 band: units side by side from the bus west, each ending in its own chest.

        y      N2  far north belt          single unit (5 wide):  P > c
        y+1    N1  near north belt         pair unit (9 wide):    F > P > c
        y+2    inserters for N1 (x), N2 (x+1), pole (x+2) over each machine
        y+3..5 machines; between them, on y+4, an inserter east and the chest
        y+6    inserters for S1 (x), S2 (x+1), pole (x+2) under each machine
        y+7    S1  near south belt
        y+8    S2  far south belt
    A machine gets the inserter of a belt only if its recipe takes that belt's item. P makes the
    item; F (feeder) makes the one ingredient that is not on a belt and hands it to P.
    Returns (top row, [(item, chest centre, stand centre)])."""
    from .layout import Row
    p = bus.p
    y = bus.top - bus.BAND * bus.bands
    bus.bands += 1
    p.phase = bus.bands
    width = sum(9 if f else 5 for _, f in units)
    x = bus.row_east - width + 1
    used = {lane for lane, item in belts.items()
            for it, f in units for r in (it, f) if r and any(i == item for i, _ in rec[r]["ingredients"])}
    rows = {"N2": y, "N1": y + 1, "S1": y + 7, "S2": y + 8}
    for lane in used:
        p.held.update((x + i, rows[lane]) for i in range(width))
    depots, cx = [], x
    for item, feeder in units:
        chain = ([(feeder, cx), (item, cx + 4)] if feeder else [(item, cx)])
        for recipe, mx in chain:
            p.add(machine, mx, y + 3, recipe=recipe)
            takes = {i for i, _ in rec[recipe]["ingredients"]}
            for lane in sorted(used):
                if belts[lane] in takes:
                    dx, dy, ins, drop = SLOT[lane]
                    p.add(ins, mx + dx, y + dy, drop=drop)
            p.add(POLE, mx + 2, y + 2)
            p.add(POLE, mx + 2, y + 6)
            p.add("inserter", mx + 3, y + 4, drop="east")
        end = chain[-1][1] + 4
        bar = (bars or {}).get(item, MALL_BAR)
        p.add(chest, end, y + 4, **({"bar": bar} if chest == "iron-chest" else {}), role="mall")
        depots.append((item, (end + 0.5, y + 4.5), (end + 0.5, y + 3.5)))
        cx = end + 1
    row = Row(p, x, width, {lane: (rows[lane], "in", belts[lane]) for lane in used})
    for lane in sorted(used, key=lambda l: -rows[l]):        # south belts first
        bus.tap(belts[lane], rows[lane], row, band=y)
    bus._poles(y)
    return y, depots


def gate_pieces(p, gates):
    """The first belt of each gate becomes the last underground of the corridor crossing."""
    for gx in gates:
        for e in p.entities:
            if e["item"] == "transport-belt" and (math.floor(e["x"]), math.floor(e["y"])) == (gx, _gate_y()):
                e.update(item="underground-belt", ug="output", dir="north")


def _gate_y():
    from . import scale
    return scale.GATE_Y


def mall(logistic=False, rows2=None, bars=None, draw=False):
    """mall-1 and mall-2 on one bus. `rows2` is a list of unit lists per mall-2 band (None: only
    mall-1). Returns (mall-1 Plan, mall-1 depots, mall-2 Plan or None, mall-2 depots)."""
    from . import scale
    from .layout import Bus, Plan
    chest = "passive-provider-chest" if logistic else "iron-chest"
    p = Plan("mall-1", "Builder-supply mall, stage 1 (today's research), south part of v2 slot W: own bus "
             f"(iron x={MALL_X}, copper x={MALL_X + 3}, gates at y={scale.GATE_Y}), 3 gear and 3 cable>circuit "
             "assembler 2, then one band of eleven machines each filling its own chest: belt (3), inserter (2), "
             "assembler 1, electric drill, gear, pipe, magazine, repair pack. Iron joins the iron lane from the side "
             "(plans/mall-feed.json); the copper gate is the last piece of the crossing under the trunk and the "
             "rail corridor that mall-feed brings. "
             "The chests are builder depots now and passive providers once robots fetch from them "
             "(bin/mall plan --logistic). agent/mall.py",
             reserve=[q.stem for q in PLANS.glob("*.json") if not q.stem.startswith("mall-")])
    bus = Bus(p, MALL_X, top=scale.GATE_Y - 15, row_east=MALL_X - 4)
    bus.lane(FE, scale.GATE_Y)
    bus.lane(CU, scale.GATE_Y)
    bus.row(GEAR, 3, {"N1": FE}, GEAR, AM2, stock=0, double=("N1",))
    bus.row(CHIP, 3, {"S1": FE}, CHIP, AM2, stock=0, feeder={"recipe": CABLE, "inputs": {"N1": CU}})
    depots = []
    for items, inputs in MALL_ROWS:
        _, got = mall_row(bus, items, inputs or MALL_CHEST_INPUTS, chest=chest)
        depots += got
    p.phase = 0
    # Power from the trunk's pole row (east-iron-1), 7 tiles at most between poles; y = -33 is
    # the corridor's middle row (docs/scale.md), clear of the tracks at -36..-35 and -32..-31.
    for y in (scale.GATE_Y - 6, scale.GATE_Y, scale.GATE_Y + 4, scale.TRUNK_POLE_Y):
        p.add(POLE, MALL_X - 1, y)
    gate_pieces(p, [CU_GATE])
    k = len(p.entities)
    p2, depots2 = None, []
    if rows2:
        rec, _ = recipes()
        first = bus.top - bus.BAND * (bus.bands - 1) - 2          # mall-1's northmost bus pole row
        bus.bands += MALL2_SKIP
        p.phase = bus.bands
        top = bus.top - bus.BAND * bus.bands
        for y in range(first - 6, top + 2, -6):                  # poles across the skipped band
            p.add(POLE, MALL_X - 1, y)
        for units in rows2:
            if units:
                _, got = unit_row(bus, units, MALL2_BELTS, rec, chest=chest, bars=bars)
                depots2 += got
        p2 = Plan.__new__(Plan)
        p2.__dict__.update(p.__dict__)
        p2.name = "mall-2"
        p2.description = ("Builder-supply mall, stage 2: three bands north of mall-1 on its bus (iron, gear, "
                          "copper, circuit belts on both sides of every machine). Each unit makes one item "
                          "into its own chest, with a feeder machine beside it when one ingredient is not on "
                          "a belt (belt > underground, inserter > long-handed, pipe > pipe-to-ground). Machines "
                          "per item and chest sizes from the queue's needs per hour (bin/mall demand). agent/mall.py")
        p2.entities, p2.order = p.entities[k:], p.order[k:]
        p2.problems = list(p.problems)
    for e in (p.entities + (p2.entities if p2 else [])):
        if logistic and e.get("role") == "mall":
            e["replace"] = True
            e.pop("bar", None)
    picture = p.draw(margin=1) if draw else None
    p.entities, p.order = p.entities[:k], p.order[:k]
    p.tiles = {t: i for t, i in p.tiles.items() if i < k}
    if p2:
        p2.tiles = {t: i - k for t, i in p2.tiles.items() if i >= k}
        p2.picture = picture
    p.picture = picture
    return p, depots, p2, depots2


# --- the feed -------------------------------------------------------------------------------

def chain(p, points, last=None, avoid=()):
    """One belt through the points, routed segment by segment (each segment's end tile is the
    next one's start)."""
    for i, (a, b) in enumerate(zip(points, points[1:])):
        final = i == len(points) - 2
        n = len(p.entities)
        p.route(a, b, last=last if final else None, avoid=avoid)
        if not final and len(p.entities) > n and p.tiles.get(tuple(b)) == len(p.entities) - 1:
            del p.tiles[tuple(b)]          # the next segment lays its own first piece here
            p.entities.pop()
            p.order.pop()


def feed(quiet=False):
    """plans/mall-feed.json: copper from x-copper-01 to the mall's copper gate."""
    from . import scale
    from .layout import Plan
    p = Plan("mall-feed", "Copper for the mall (agent/mall.py; iron comes from x-east-trunk's belt B): "
             f"x-copper-01's belt on past its depot chests from {CU_START}, east of the rocket block, west "
             f"south of the trunk, under the trunk and the rail corridor to the gate ({CU_GATE},{scale.GATE_Y}).",
             reserve=[q.stem for q in PLANS.glob("*.json") if q.stem not in ("mall-feed", "mall-1")])
    south, out = TRUNK_UNDER
    chain(p, [CU_START] + CU_VIA + [(CU_GATE, south + 1)], last="north", avoid={(CU_GATE, y) for y in range(out, south + 1)})
    p.add("underground-belt", CU_GATE, south, dir="north", ug="input")
    p.add("underground-belt", CU_GATE, out, dir="north", ug="output")
    rows = scale.GRID["crossing"]          # in, out, in, out from the corridor's south edge
    for k, dy in enumerate(rows[:-1]):     # the last piece is mall-1's gate
        p.add("underground-belt", CU_GATE, scale.GRID["y0"] + dy, dir="north", ug="input" if k % 2 == 0 else "output")
    return p


# --- reports ---------------------------------------------------------------------------------

def design():
    """Everything the plan and the reports need: need, rate, targets, units."""
    from .world import World
    rec, data = recipes()
    world = World()
    names = queued_names()
    need = plan_need(names, world.solid)
    rate = build_rate()
    b = budget()
    growth = b.get("growth", 1.0)
    from .extent import income
    inc = income()
    iron_cap = b.get("shares", {}).get("builders", 1.0) * inc.get(FE, 0)
    want, scale_ = targets(need, rate, growth, iron_cap, rec)
    plain = inserter_rate(data)
    made1 = Counter()
    for items, _ in MALL_ROWS:
        for item in items:
            made1[item] += min(plain, craft_rate(rec, data, item, item))
    rows2, left = choose(want, made1, rec, data, MALL2_BELTS, MALL_X - 4 - MALL2_WEST + 1, MALL2_BANDS)
    rows2 = keep_order(rows2, saved_rows())
    bars = {item: bar_for(item, want.get(item, 0)) for row in rows2 for item, _ in row}
    return dict(rec=rec, data=data, names=names, need=need, rate=rate, growth=growth, income=inc,
                iron_cap=iron_cap, want=want, scale=scale_, made1=made1, rows2=rows2, left=left, bars=bars)


def print_demand(d=None):
    d = d or design()
    rec = d["rec"]
    total = sum(d["need"].values())
    print(f"{len(d['names'])} plans (queue + waiting for research), {total} items still to place")
    print(f"builders {d['rate']}/min measured x growth {d['growth']} = {d['rate'] * d['growth']:.0f} items/min wanted; "
          f"iron cap {d['iron_cap']:.0f}/min (builders' share of income {d['income'].get(FE, 0):.0f}); scale {d['scale']:.2f}")
    print(f"  {'item':28}{'need':>7}{'/hour':>8}  made by")
    in2 = Counter(i for row in d["rows2"] for i, _ in row)
    for item, n in d["need"].most_common(40):
        w = d["want"][item]
        who = (f"mall-1 {d['made1'][item]:.0f}/min" if item in d["made1"] else "") + \
              (f" mall-2 x{in2[item]}" if item in in2 else "")
        if not who:
            why = next((l[2] for l in d["left"] if l[0] == item), "")
            who = f"hand-crafted ({why})" if why else "hand-crafted"
        print(f"  {item:28}{n:7}{w * 60:8.0f}  {who}")
    iron = sum(plates(rec, i, r).get(FE, 0) for i, r in d["want"].items())
    copper = sum(plates(rec, i, r).get(CU, 0) for i, r in d["want"].items())
    steel = sum(plates(rec, i, r).get(STEEL, 0) for i, r in d["want"].items())
    print(f"plates for the whole wanted rate: iron {iron:.0f}/min, copper {copper:.0f}/min, steel {steel:.0f}/min")


def lane_load(d, rows2=None):
    """{belt item: per min} the mall-1 chest row and mall-2 take at the target rates (capped by
    what the units can make)."""
    rec, data = d["rec"], d["data"]
    load = Counter()
    units = Counter(i for row in (rows2 or d["rows2"]) for i, _ in row)
    feeders = {i: f for row in (rows2 or d["rows2"]) for i, f in row}
    for item, r in d["want"].items():
        got = min(r, d["made1"].get(item, 0))
        if units[item]:
            got = min(r, d["made1"].get(item, 0) + units[item] * unit_rate(rec, data, item, feeders[item]))
        if got <= 0:
            continue
        for plate, n in plates(rec, item, got, stop=(FE, CU, GEAR, CHIP)).items():
            load[plate] += n
    return load


def print_rates(d=None):
    d = d or design()
    rec, data = d["rec"], d["data"]
    load = lane_load(d)
    plain = inserter_rate(data)
    gear_cap = 3 * min(craft_rate(rec, data, GEAR, GEAR), 2 * plain / 2)       # 3 machines, 2 inserters of iron
    chip_cap = 3 * min(craft_rate(rec, data, CHIP, CHIP), plain, 2 * plain / 3)  # 3 pairs, cable handed over
    print(f"lane loads at the target rates (mall-1 chest row + mall-2):")
    for item in (FE, GEAR, CHIP, CU):
        print(f"  {item:22}{load.get(item, 0):8.0f}/min")
    print(f"mall-1's rows make gears {gear_cap:.0f}/min, circuits {chip_cap:.0f}/min")
    raw = Counter()
    for item, n in load.items():
        raw.update(plates(rec, item, n))
    print(f"plates at the gates: iron {raw.get(FE, 0):.0f}/min, copper {raw.get(CU, 0):.0f}/min")


def depot_lines(depots):
    return [json.dumps({"item": item, "chest": list(chest), "stand": list(stand), "mall": True})
            for item, chest, stand in depots]


def save_plan(logistic=False, quiet=False, dry=False):
    d = design()
    p1, dep1, p2, dep2 = mall(logistic, rows2=d["rows2"], bars=d["bars"], draw=not quiet)
    if not quiet:
        print(p1.picture)
    for p in (p1, p2):
        if p is None:
            continue
        print(f"{p.name}: {len(p.entities)} entities: {p.bill()}")
    if p1.problems:
        print("problems:\n  " + "\n  ".join(p1.problems))
        return 1
    print("mall-2 units per band: " + " | ".join(", ".join(i + (f"<{f}" if f else "") for i, f in row) for row in d["rows2"]))
    if d["left"]:
        print("left out: " + ", ".join(f"{i} ({why})" for i, _, why in d["left"][:12]))
    if dry:
        return 0
    print(p1.save())
    if p2:
        print(p2.save(units=[[list(u) for u in row] for row in d["rows2"]]))
    from . import oil
    oil.check([p1.name] + ([p2.name] if p2 else []))
    print("config/depots.json lines (the owner adds them):")
    for line in depot_lines(dep1 + dep2):
        print("  " + line)
    return 0


def save_feed(quiet=False, dry=False):
    p = feed()
    if not quiet:
        print(p.draw(margin=1) if p.entities and len(p.entities) < 200 else "")
    print(f"{p.name}: {len(p.entities)} entities: {p.bill()}")
    if p.problems:
        print("problems:\n  " + "\n  ".join(p.problems))
        return 1
    if not dry:
        print(p.save())
        from . import oil
        oil.check([p.name, "mall-1"])
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    flags = {a for a in argv if a.startswith("-")}
    args = [a for a in argv if not a.startswith("-")]
    cmd = args[0] if args else "demand"
    if cmd == "demand":
        print_demand()
    elif cmd == "rates":
        print_rates()
    elif cmd == "plan":
        sys.exit(save_plan("--logistic" in flags, "-q" in flags, "--dry" in flags))
    elif cmd == "feed":
        sys.exit(save_feed("-q" in flags, "--dry" in flags))
    elif cmd == "depots":
        d = design()
        _, dep1, _, dep2 = mall(rows2=d["rows2"], bars=d["bars"])
        for line in depot_lines(dep1 + dep2):
            print(line)
    else:
        print(__doc__)
        sys.exit(2)
