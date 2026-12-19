"""Bricks: how many the factory needs, how many it can make, and the belts that bring the
bricks of the stone cell on the SW patch (x-patch-01, bin/expand) home with its coal by belt.

  bin/bricks                 demand and supply per minute, and the gap (no RCON)
  bin/bricks brick-west [-q] generate plans/brick-west.json (coal out to x-patch-01's feeder
                             chests, its bricks home into brick-1's brick belt)

Demand (no fixed numbers): every planned machine at the end of a brick chain (a recipe whose
product no other planned machine uses: science packs, the silo) at full speed, with the bricks
and stone inside its ingredients (walls, electric furnaces, rails, concrete) counted from the
recipe table of runtime/world.db; plus the builders' tap of config/plan-graph.json `depots`;
times the budget `growth` (the factory is short until it makes that many times what it uses).
A one-off recipe (the silo: one craft) is stock, not a rate: its bricks are listed apart.

Supply: the stone drills and brick furnaces of every plan at their game speeds (drill 0.5/s
with the force's mining productivity, furnace speed per tier), bricks limited by the stone that
reaches the furnaces (2 stone a brick) after the rails take theirs.
"""
import json
import math
import sqlite3
import sys

from .paths import ROOT

PLANS = ROOT / "plans"
GRAPH = ROOT / "config" / "plan-graph.json"

# Game physics (prototype values, not choices).
CRAFT_SPEED = {"assembling-machine-1": 0.5, "assembling-machine-2": 0.75, "assembling-machine-3": 1.25,
               "stone-furnace": 1, "steel-furnace": 2, "electric-furnace": 2}
DRILL_RATE = 0.5          # electric mining drill, ore per second before productivity
ONE_OFF = {"rocket-silo"}  # recipes made once: their bricks are a stock, not a rate
BASE = ("stone-brick", "stone")


def recipes(db=None):
    """{recipe: (seconds, {ingredient: n}, {product: n})} from the game's recipe table."""
    db = db or sqlite3.connect(ROOT / "runtime" / "world.db")
    out = {}
    for name, sec in db.execute("select name, seconds from recipe"):
        out[name] = (sec, {}, {})
    for r, item, n in db.execute("select recipe, item, amount from ingredient"):
        if r in out:
            out[r][1][item] = n
    for r, item, n in db.execute("select recipe, item, amount from product"):
        if r in out:
            out[r][2][item] = n
    return out


def content(item, book, made, seen=()):
    """{base item: n} inside one `item` (stone-brick and stone), following only the recipes in
    `made` (the planned machines' recipes): a wall made in the factory holds 5 bricks, a rail 1
    stone. The bricks are not split further into stone."""
    if item in BASE:
        return {item: 1.0}
    r = next((m for m in made if item in book.get(m, (0, {}, {}))[2]), None)
    if r is None or r in seen:
        return {}
    sec, ins, outs = book[r]
    out = {}
    for ing, n in ins.items():
        for base, k in content(ing, book, made, seen + (r,)).items():
            out[base] = out.get(base, 0) + n * k / outs[item]
    return out


def machines():
    """[(plan, machine, recipe)] of every planned machine with a recipe."""
    out = []
    for path in sorted(PLANS.glob("*.json")):
        try:
            ents = json.loads(path.read_text(encoding="utf-8"))["entities"]
        except (OSError, ValueError, KeyError):
            continue
        out += [(path.stem, e["item"], e["recipe"]) for e in ents if e.get("recipe")]
    return out


def demand(book=None, planned=None, graph=None):
    """{"rate": {stone-brick, stone: per minute}, "stock": {...}, "by": {recipe: {...}}, ...}"""
    book = book if book is not None else recipes()
    planned = planned if planned is not None else machines()
    graph = graph if graph is not None else json.loads(GRAPH.read_text(encoding="utf-8"))
    made = {r for _, _, r in planned}
    used = {ing for r in made if r in book for ing in book[r][1]}
    rate, stock, by = {b: 0.0 for b in BASE}, {b: 0.0 for b in BASE}, {}
    for plan, machine, r in planned:
        if r not in book:
            continue
        sec, ins, outs = book[r]
        if any(p in used for p in outs) or r in ("stone-brick",):
            continue    # an intermediate: its consumer counts it
        inside = {}
        for ing, n in ins.items():
            for base, k in content(ing, book, made).items():
                inside[base] = inside.get(base, 0) + n * k
        if not inside:
            continue
        crafts = CRAFT_SPEED.get(machine, 1) / sec * 60
        for base, n in inside.items():
            if r in ONE_OFF:
                stock[base] += n
            else:
                rate[base] += n * crafts
                by.setdefault(r, {}).setdefault(base, 0)
                by[r][base] += n * crafts
    taps = {b: graph["depots"].get(b, {}).get("tap", 0) for b in BASE}
    growth = graph["budget"].get("growth", 1.0)
    want = {b: (rate[b] + taps[b]) * growth for b in BASE}
    now = {b: rate[b] + taps[b] for b in BASE}
    return {"rate": rate, "taps": taps, "now": now, "growth": growth, "want": want, "stock": stock, "by": by}


def supply(productivity=0.0, db=None):
    """Stone the planned drills mine and bricks the planned brick furnaces make, per minute.
    A drill is a stone drill when the tile under its centre holds stone (world.db); a furnace
    is a brick furnace when its plan makes bricks (x.item stone-brick, brick in its name, the stone
    mines' own furnaces); where two plans put furnaces on one spot (coal-2 upgrades) the higher tier counts."""
    db = db or sqlite3.connect(ROOT / "runtime" / "world.db")
    stone = {(x, y) for x, y in db.execute("select x, y from resource where name = 'stone'")}
    drills, spot = 0, {}
    tier = {"stone-furnace": 0, "steel-furnace": 1, "electric-furnace": 2}
    for path in sorted(PLANS.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        bricks = ("brick" in path.stem or path.stem.startswith("mine-stone")
                  or (data.get("x") or {}).get("item") == "stone-brick")
        for e in data.get("entities", []):
            if e["item"] == "electric-mining-drill" and (math.floor(e["x"]), math.floor(e["y"])) in stone:
                drills += 1
            elif e["item"] in tier:
                k = (e["x"], e["y"])
                if bricks or k in spot:
                    if k not in spot or tier[e["item"]] > tier[spot[k]]:
                        spot[k] = e["item"]
    return {"drills": drills, "stone": drills * DRILL_RATE * (1 + productivity) * 60,
            "furnaces": len(spot), "bricks": sum(CRAFT_SPEED[f] for f in spot.values()) / 3.2 * 60}


def report():
    d = demand()
    print("brick and stone demand per minute (planned end-of-chain machines at full speed):")
    for r, v in sorted(d["by"].items()):
        print(f"  {r:26} " + "  ".join(f"{k} {n:6.0f}" for k, n in v.items()))
    for b in BASE:
        print(f"  {b:12} machines {d['rate'][b]:6.0f} + builders {d['taps'][b]:4.0f} = {d['now'][b]:6.0f}"
              f"; with growth x{d['growth']:g}: {d['want'][b]:6.0f}")
    if any(d["stock"].values()):
        print("  one-off stock: " + ", ".join(f"{k} {n:,.0f}" for k, n in d["stock"].items() if n))
    stone = 2 * d["now"]["stone-brick"] + d["now"]["stone"]
    print(f"stone for that: {stone:.0f}/min now ({2 * d['want']['stone-brick'] + d['want']['stone']:.0f} with growth)")
    s = supply()
    print(f"planned supply: {s['drills']} stone drills = {s['stone']:.0f} stone/min (no productivity bonus);"
          f" {s['furnaces']} brick furnaces = {s['bricks']:.0f} bricks/min if fed")


# --- brick-west: the SW stone cell's bricks home, coal out ---------------------------------

CELL = "x-patch-01"
HOME_BRICKS = (-60, -35)    # under brick-1's brick belt (row -36, flowing east to its column): side-load from the south


def brick_west():
    """Coal by belt from the tail of mine-stone-1's coal belt (-61,17) west to the coal feeder chests of x-patch-01 (an inserter into one chest of each lane), and the cell's bricks (both lanes' outlets) home into the side of brick-1's brick belt at (-60,-36), which runs to the bus lane x = 44 and brick-1's depot."""
    from .layout import Plan
    cell = json.loads((PLANS / f"{CELL}.json").read_text(encoding="utf-8"))
    lanes = cell["x"]["array"]["lanes"]
    coal = [f for f in cell["feeders"] if f["item"] == "coal"]
    p = Plan("brick-west", brick_west.__doc__)
    # Bricks: lane 1's outlet joins lane 0's belt from the side, then home.
    p.phase = 0
    (ax, ay), (bx, by) = lanes[0]["plates_next"], lanes[1]["plates_next"]
    p.belt([(ax, ay), (ax + 2, ay)])
    p.route((bx, by), (ax + 1, ay + 1), last="north")
    p.route((ax + 3, ay), HOME_BRICKS, last="north")
    # Coal: on along mine-stone-1's coal belt past its last furnace, out west to the cell.
    p.phase = 1
    stops = []
    for lane in (0, 1):
        f = min((c for c in coal if c["lane"] == lane), key=lambda c: c["chest"][0])
        cx, cy = math.floor(f["chest"][0]), math.floor(f["chest"][1])
        p.add("inserter", cx, cy + 1, drop="north")       # picks from the belt on the standing row
        stops.append((cx, cy + 2))
    p.route((-60, 17), stops[0], last="east", avoid={stops[1], (stops[0][0] + 1, stops[0][1])})
    p.route((stops[0][0] + 1, stops[0][1]), stops[1], last="east")
    for x, y in stops:
        p.wire((x + 1, y - 1), tuple(lanes[0]["pole"]) if y < 135 else tuple(lanes[1]["pole"]))
    return p


def main():
    args = sys.argv[1:]
    if not args:
        return report()
    if args[0] == "brick-west":
        p = brick_west()
        if p.problems or "-q" not in args:
            print(p.draw() if len(p.entities) < 400 else "(too large to draw)")
        print(p.save(), len(p.entities), "entities", p.bill())
        return
    sys.exit(__doc__)
