"""Builder-supply malls: assemblers that make building items in bulk into depot chests (docs/mall.md).

  bin/mall demand              building items the queue still needs (build-queue + plans waiting
                               for research, less what stands), the mall's target rate for each
                               and who makes it
  bin/mall plan [--dry] [-q] [--relayout]   plans/mall-1.json (gear and circuit rows, one unit band) and
                               plans/mall-2.json (a steel-and-cable band, two unit bands), sized from
                               `demand`; what stands of ours in the way is mined first (replace)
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

The user's rule (2026-12-20): no resources on weak items no plan needs, and no strong items where a
weak one does the job. The mall makes belts, inserters and poles in the tiers the plans name (their
generators choose by need), assemblers and furnaces in the best researched tier, and piercing
rounds in place of plain magazines. Its own inserters and iron lane get the lowest tier that meets
their flow.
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
POLE = "small-electric-pole"         # layout saves it as the best researched pole (layout.TIER_CHAINS)
FURNACE = "electric-furnace"         # the steel row: no fuel belt reaches the mall

# --- ground (not sizes: where things stand) ------------------------------------------------
# mall-1: its own little bus in the south of slot W (docs/scale.md), iron and copper from the
# gates at y = GATE_Y, gear and circuit rows making two more lanes. Its last band (y = -88) and
# the bands of mall-2 are unit bands: every unit makes one item into its own chest; the chests
# are depots for the walking builders and become passive provider chests the day robots take
# over (bin/mall plan --logistic).
MALL_X, MALL_WEST = 150, 104
MALL_BAR = 4   # stacks a chest takes when no rate is known
# The band right north of mall-1 is kept free: the perimeter turrets of defense-ring-n/-ne stand
# on its rows (y -95..-93). West of MALL2_WEST stand oil-refinery-2 and a ring turret; north of
# the last band the pipe of oil2-ne-well (y = -140). So three bands of at most MALL2_WEST..row_east:
# the steel-and-cable band first (its lanes run north to the two unit bands above it).
MALL2_SKIP = 1           # bands left free between mall-1 and mall-2
# The mall's ground (x1, y1, x2, y2): whatever of ours stands here on no other plan's tile is
# laid over (the bands are re-laid as the units change); other plans keep their tiles.
MALL_GROUND = (MALL_WEST, -140, MALL_X + 20, -36)
MALL2_WEST = 119
# The four belts of a unit band: every machine reaches all of them (pitch 4, see unit_row). Bus
# rule (layout.Bus taps): N1's lane west of N2's, S2's west of S1's. The lanes: iron 150, copper
# 153, gear 156, circuit 159, steel 162, cable 165. The belt a recipe takes most of is a near one
# (N1, S1: fast inserters); the far ones are reached by long-handed inserters.
U0_BELTS = {"N1": GEAR, "N2": CHIP, "S2": FE, "S1": CU}          # mall-1's band: no steel
B1_BELTS = {"N1": GEAR, "N2": STEEL, "S2": FE, "S1": CHIP}       # assembler 2, fast splitter / underground
B2_BELTS = {"N1": STEEL, "N2": CABLE, "S2": FE, "S1": CU}        # medium pole, piercing rounds
MALL2_BELTS = U0_BELTS
BANDS = [(U0_BELTS, MALL_X - 4 - MALL_WEST + 1), (B1_BELTS, MALL_X - 4 - MALL2_WEST + 1),
         (B2_BELTS, MALL_X - 4 - MALL2_WEST + 1)]
INTER_WIDTH = MALL_X - 4 - MALL2_WEST + 1      # the steel-and-cable band
# Items the mall makes in place of a weaker one once the better one's recipe is enabled (beyond
# the drop-in tiers of layout.TIER_CHAINS): turrets are filled with piercing rounds.
BETTER = {"firearm-magazine": "piercing-rounds-magazine"}
# Items that get one unit whatever the queue says: the turrets' ammunition is fetched by the
# quartermaster's haulers (agent/quartermaster.py), not counted in any plan.
ALWAYS = ("piercing-rounds-magazine",)
RELAYOUT = False         # bin/mall plan --relayout: choose the units anew even if the standing ones still serve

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
         "assembling-machine-1": 50, "iron-gear-wheel": 100, "radar": 50, "fast-transport-belt": 100,
         "fast-underground-belt": 50, "fast-splitter": 50, "assembling-machine-2": 50,
         "medium-electric-pole": 50, "piercing-rounds-magazine": 200, "steel-furnace": 50}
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


def norm(unit):
    """A unit as a tuple: (item, its feeder, the feeder's feeder, ...); a saved [item, None] works."""
    return tuple(x for x in unit if x)


def unit_for(item, rec, belts, can=("crafting", "advanced-crafting"), depth=2):
    """How a unit machine makes `item` from its band's belts: (item,) when every ingredient is
    on a belt, (item, feeder, ...) when one ingredient is made by a feeder machine beside it
    (which may have a feeder of its own, `depth` feeders at most), None when it cannot (wood,
    fluids, two ingredients missing, a chain too long)."""
    def ok(r):
        return r and r["enabled"] and not r["fluids"] and set(r["categories"] or ["crafting"]) & set(can)

    on = set(belts.values())
    chain = [item]
    while True:
        r = rec.get(chain[-1])
        if not ok(r):
            return None
        missing = [i for i, _ in r["ingredients"] if i not in on]
        if not missing:
            return tuple(chain)
        if len(missing) > 1 or len(chain) > depth or missing[0] in chain:
            return None
        chain.append(missing[0])


def doubled(rec, recipe, belts, lane):
    """A near belt whose machine takes nothing from the far belt of the same side gets a second
    inserter in the far belt's slot (unit_row)."""
    takes = {i for i, _ in rec[recipe]["ingredients"]}
    far = lane[0] + "2"
    return lane[1] == "1" and belts.get(lane) in takes and belts.get(far) not in takes


def unit_rate(rec, data, unit, belts=None, near="inserter", far="long-handed-inserter"):
    """Items a minute one unit hands to its chest: every machine of the chain, the inserters of
    each belt it takes from (near belts N1/S1, two when the far belt of that side is not used;
    far belts N2/S2), each hand-over and the chest's inserter (one item a swing)."""
    unit = norm(unit)
    belts = belts or MALL2_BELTS
    swing = inserter_rate(data, near)

    def made(k):
        item = unit[k]
        r = rec[item]
        m = sum(n for i, n in r["products"] if i == item)
        limits = [craft_rate(rec, data, item, item)]
        hand = {}
        for lane, it in belts.items():
            hand[it] = inserter_rate(data, near if lane[1] == "1" else far) * (2 if doubled(rec, item, belts, lane) else 1)
        for ing, n in r["ingredients"]:
            got = min(swing, made(k + 1)) if k + 1 < len(unit) and ing == unit[k + 1] else hand.get(ing, swing)
            limits.append(got / n * m)
        return min(limits)
    return min(made(0), swing)


def hand_seconds(rec, item, seen=()):
    """Seconds of hand crafting one `item` costs a builder (every assembled intermediate; plates
    are smelted): what a mall unit saves the builders."""
    r = rec.get(item)
    if not r or item in seen or set(r["categories"] or ["crafting"]) - {"crafting", "advanced-crafting"}:
        return 0.0
    made = sum(n for i, n in r["products"] if i == item) or 1
    return (r["seconds"] + sum(n * hand_seconds(rec, i, seen + (item,)) for i, n in r["ingredients"])) / made


def width_of(unit):
    return 4 * len(norm(unit)) + 1


def choose(want, rec, data, bands, near="inserter", made_elsewhere=None, first=()):
    """Units for the unit bands: every wanted item the belts of some band can make gets one
    unit, then more units go to the item with the largest shortfall while a band has room.
    Items only one band can make are placed first. `bands` is [(belts, width)]. Returns
    ([[unit, ...] per band], left out [(item, short, why)])."""
    made_elsewhere = made_elsewhere or {}
    room = [w for _, w in bands]
    out, left, todo = [[] for _ in bands], [], []
    for item in sorted(want, key=lambda i: -want[i]):
        short = want[item] - made_elsewhere.get(item, 0)
        if short <= 0:
            continue
        opts = [(k, u) for k, (belts, _) in enumerate(bands) for u in [unit_for(item, rec, belts)] if u]
        if not opts:
            left.append((item, round(short, 2), "not from the belts"))
            continue
        todo.append([item, short, opts])
    worth = {t[0]: hand_seconds(rec, t[0]) for t in todo}
    todo.sort(key=lambda t: (t[0] not in first, -want[t[0]] * worth[t[0]]))   # hand-crafting time saved first

    def place(t):
        for k, u in sorted(t[2], key=lambda o: -room[o[0]]):    # the band with the most room
            if room[k] >= width_of(u):
                out[k].append(u)
                room[k] -= width_of(u)
                t[1] -= unit_rate(rec, data, u, bands[k][0], near)
                return True
        return False
    for t in todo:
        if not place(t):
            left.append((t[0], round(t[1], 2), "no room"))
    while True:
        gone = {x[0] for x in left}
        open_ = [t for t in todo if t[1] > 1e-9 and t[0] not in gone]
        if not open_:
            break
        t = max(open_, key=lambda t: t[1] * worth[t[0]])
        if not place(t):
            left.append((t[0], round(t[1], 2), "no room"))
    for k in range(len(out)):                        # one item's units side by side
        order = {u: n for n, u in enumerate(dict.fromkeys(out[k]))}
        out[k].sort(key=lambda u: order[u])
    return out, left


def keep_order(rows, saved):
    """The saved band layout when it holds the same units (so a new demand count does not move
    standing machines); otherwise the new one."""
    def norm_all(rs):
        return sorted(norm(u) for r in rs for u in r)
    if saved and norm_all(saved) == norm_all(rows) and len(saved) <= len(rows):
        return [[norm(u) for u in r] for r in saved] + [[] for _ in range(len(rows) - len(saved))]
    return [[norm(u) for u in r] for r in rows]


def saved_rows():
    try:
        data = json.loads((PLANS / "mall-2.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data.get("bands") or None


def bar_for(item, per_min, chest="iron-chest"):
    """Stacks a chest takes before its inserter stops: one hour of the item's target rate."""
    return max(1, min(CHEST_SLOTS[chest], math.ceil(per_min * 60 / STACK.get(item, 50))))


# --- layout -------------------------------------------------------------------------------------

SLOT = {"N1": (0, 2, "inserter", "south"), "N2": (1, 2, "long-handed-inserter", "south"),
        "S1": (0, 6, "inserter", "north"), "S2": (1, 6, "long-handed-inserter", "north")}


def chain_flows(rec, unit, rate):
    """Items a minute each machine of a unit's chain makes when the unit makes `rate`."""
    unit = norm(unit)
    out = [rate]
    for k in range(1, len(unit)):
        r = rec[unit[k - 1]]
        made = sum(n for i, n in r["products"] if i == unit[k - 1]) or 1
        out.append(out[-1] / made * sum(n for i, n in r["ingredients"] if i == unit[k]))
    return out


def inserter_for(flow, plain, fast="fast-inserter", times=1):
    """The lowest inserter tier that moves `flow` a minute (with `times` of them): the user's rule,
    tiers by need. `plain` is one plain inserter's items a minute (0: unknown, plain)."""
    return "inserter" if not plain or flow <= plain * times * 1.0 + 1e-9 or not fast else fast


def unit_row(bus, units, belts, rec, chest="iron-chest", bars=None, machine=AM2, rates=None, plain=0,
             fast="fast-inserter"):
    """A unit band: units side by side from the bus west, each ending in its own chest.

        y      N2  far north belt          one machine (5 wide):   P > c
        y+1    N1  near north belt         with a feeder (9):      F > P > c
        y+2    inserters for N1 (x), N2 (x+1), pole (x+2) over each machine
        y+3..5 machines; between them, on y+4, an inserter east and the chest
        y+6    inserters for S1 (x), S2 (x+1), pole (x+2) under each machine
        y+7    S1  near south belt
        y+8    S2  far south belt
    A machine gets the inserter of a belt only if its recipe takes that belt's item; a near
    inserter is a fast one only where the unit's rate (`rates`: {item: per min of one unit})
    needs more than `plain` items a minute. P makes the item; F (feeder) makes the one ingredient that is not on a belt and hands it to P; a feeder
    may have a feeder of its own (G > F > P > c, 13 wide).
    Returns (top row, [(item, chest centre, stand centre)])."""
    from .layout import Row
    p = bus.p
    y = bus.top - bus.BAND * bus.bands
    bus.bands += 1
    p.phase = bus.bands
    units = [norm(u) for u in units]
    width = sum(width_of(u) for u in units)
    x = bus.row_east - width + 1
    used = {lane for lane, item in belts.items()
            for u in units for r in u if any(i == item for i, _ in rec[r]["ingredients"])}
    rows = {"N2": y, "N1": y + 1, "S1": y + 7, "S2": y + 8}
    for lane in used:
        p.held.update((x + i, rows[lane]) for i in range(width))
    depots, cx = [], x
    for unit in units:
        line = list(reversed(unit))                 # the deepest feeder first, the product last
        flows = list(reversed(chain_flows(rec, unit, (rates or {}).get(unit[0], 0))))
        for k, recipe in enumerate(line):
            mx = cx + 4 * k
            p.add(machine, mx, y + 3, recipe=recipe)
            r = rec[recipe]
            made = sum(n for i, n in r["products"] if i == recipe) or 1
            takes = {i: n for i, n in r["ingredients"]}
            for lane in sorted(used):
                if belts[lane] in takes:
                    dx, dy, ins, drop = SLOT[lane]
                    two = doubled(rec, recipe, belts, lane)
                    if ins == "inserter":
                        ins = inserter_for(flows[k] / made * takes[belts[lane]], plain, fast, 2 if two else 1)
                    p.add(ins, mx + dx, y + dy, drop=drop)
                    if two:
                        p.add(ins, mx + 1, y + dy, drop=drop)
            p.add(POLE, mx + 2, y + 2)
            p.add(POLE, mx + 2, y + 6)
            p.add(inserter_for(flows[k], plain, fast), mx + 3, y + 4, drop="east")
        end = cx + 4 * len(line)
        item = unit[0]
        bar = (bars or {}).get(item, MALL_BAR)
        p.add(chest, end, y + 4, bar=bar, role="mall")
        depots.append((item, (end + 0.5, y + 4.5), (end + 0.5, y + 3.5)))
        cx = end + 1
    row = Row(p, x, width, {lane: (rows[lane], "in", belts[lane]) for lane in used})
    for lane in sorted(used, key=lambda l: -rows[l]):        # south belts first
        bus.tap(belts[lane], rows[lane], row, band=y)
    bus._poles(y)
    return y, depots


def inter_row(bus, steel, cable):
    """The band that makes the unit bands' two extra lanes: `steel` electric furnaces (iron from
    N1, steel out on S1) and, east of them, `cable` assemblers (copper from N2, cable out on S2).
    Steel and then cable become new lanes east of the bus. Returns the band's top row."""
    p = bus.p
    y = bus.top - bus.BAND * bus.bands
    bus.bands += 1
    p.phase = bus.bands
    xc = bus.row_east - 3 * cable + 1
    xs = xc - 3 * steel
    fr = p.machine_row(xs, y, steel, FURNACE, None, {"N1": ("in", FE), "S1": ("out", STEEL)}) if steel else None
    cr = p.machine_row(xc, y, cable, AM2, CABLE, {"N2": ("in", CU), "S2": ("out", CABLE)}) if cable else None
    if fr:
        bus.tap(FE, y + 1, fr, band=y)
    if cr:
        bus.tap(CU, y, cr, band=y)
    if fr:
        bus._product(fr, "S1", STEEL, 0, "start", y)
    if cr:
        bus._product(cr, "S2", CABLE, 0, "start", y)
    bus._poles(y)
    return y


def gate_pieces(p, gates):
    """The first belt of each gate becomes the last underground of the corridor crossing."""
    for gx in gates:
        for e in p.entities:
            if e["item"] == "transport-belt" and (math.floor(e["x"]), math.floor(e["y"])) == (gx, _gate_y()):
                e.update(item="underground-belt", ug="output", dir="north")


def _gate_y():
    from . import scale
    return scale.GATE_Y


def mark_replace(p, entities):
    """`replace` on every entity whose spot something of ours stands on that is not the same
    thing (another tier of it on the same centre is upgraded, another belt piece is swapped by
    the builder): the builder mines it first. A re-laid band is scrap and build in one go."""
    from .layout import base, BELTS, same_family
    if not entities:
        return
    xs = [e["x"] for e in entities]
    ys = [e["y"] for e in entities]
    try:
        rows = p.world.db.execute(
            "select name, x, y, x1, y1, x2, y2 from entity where force = 'player' and type not in ('character', 'tree') "
            "and x between ? and ? and y between ? and ?", (min(xs) - 3, max(xs) + 3, min(ys) - 3, max(ys) + 3)).fetchall()
    except Exception:
        return
    at = {}
    for name, x, y, x1, y1, x2, y2 in rows:
        for tx in range(math.floor(x1 + 0.05), math.ceil(x2 - 0.05)):
            for ty in range(math.floor(y1 + 0.05), math.ceil(y2 - 0.05)):
                at[(tx, ty)] = (name, x, y)
    for e in entities:
        for c in p.footprint(e):
            o = at.get(c)
            if not o:
                continue
            same = (o[1], o[2]) == (e["x"], e["y"]) and (
                same_family(o[0], e["item"]) or (base(o[0]) in BELTS and base(e["item"]) in BELTS))
            if not same:
                e["replace"] = True
                break


def mall(logistic=False, bands=None, inter=(0, 0), bars=None, draw=False, rows=(3, 3), need=None):
    """mall-1 and mall-2 on one bus. `bands` is a list of unit lists, one per unit band: the
    first is mall-1's last band, the others mall-2's bands north of the steel-and-cable band
    (`inter` = (electric furnaces, cable assemblers)). Returns (mall-1 Plan, mall-1 depots,
    mall-2 Plan or None, mall-2 depots). `rows` is (gear assemblers, circuit pairs) of mall-1's
    intermediate rows: they grow west, the standing machines keep their place. `need` picks the
    inserter tiers: {"rates": {item: per min of one unit}, "plain": one plain inserter's items a
    minute, "fast": the faster tier, "gear": the gear row's near inserter}."""
    need = need or {}
    ins = dict(rates=need.get("rates"), plain=need.get("plain", 0), fast=need.get("fast", "fast-inserter"))
    from . import scale
    from .layout import Bus, Plan
    chest = "passive-provider-chest" if logistic else "iron-chest"
    bands = [list(b) for b in (bands or [[]])]
    rec, _ = recipes()
    p = Plan("mall-1", "Builder-supply mall, stage 1, south part of v2 slot W: own bus "
             f"(iron x={MALL_X}, copper x={MALL_X + 3}, gates at y={scale.GATE_Y}), 3 gear and 3 cable>circuit "
             "assemblers making the gear and circuit lanes, then one unit band (gear, circuit, iron, copper belts): "
             "every unit makes one item into its own chest, with feeder machines beside it for an ingredient no "
             "belt carries (fast belt < belt, fast inserter < inserter, ...). Iron joins the iron lane from the side "
             "(plans/mall-feed.json); the copper gate is the last piece of the crossing under the trunk and the "
             "rail corridor that mall-feed brings. "
             "The chests are builder depots now and passive providers once robots fetch from them "
             "(bin/mall plan --logistic). agent/mall.py",
             reserve=[q.stem for q in PLANS.glob("*.json") if not q.stem.startswith("mall-")],
             adopt=[MALL_GROUND])          # scrap and build: what stands of ours here is mined first (mark_replace)
    bus = Bus(p, MALL_X, top=scale.GATE_Y - 15, row_east=MALL_X - 4)
    bus.lane(FE, scale.GATE_Y)
    bus.lane(CU, scale.GATE_Y)
    bus.row(GEAR, rows[0], {"N1": FE}, GEAR, AM2, stock=0, double=("N1",), near=need.get("gear", "inserter"))
    bus.row(CHIP, rows[1], {"S1": FE}, CHIP, AM2, stock=0, feeder={"recipe": CABLE, "inputs": {"N1": CU}})
    depots = []
    if bands[0]:
        _, depots = unit_row(bus, bands[0], U0_BELTS, rec, chest=chest, bars=bars, **ins)
    else:
        bus.bands += 1
    p.phase = 0
    # Power from the trunk's pole row (east-iron-1), 7 tiles at most between poles; y = -33 is
    # the corridor's middle row (docs/scale.md), clear of the tracks at -36..-35 and -32..-31.
    for y in (scale.GATE_Y - 6, scale.GATE_Y, scale.GATE_Y + 4, scale.TRUNK_POLE_Y):
        p.add(POLE, MALL_X - 1, y)
    gate_pieces(p, [CU_GATE])
    k = len(p.entities)
    p2, depots2 = None, []
    if any(bands[1:]) or any(inter):
        first = bus.top - bus.BAND * (bus.bands - 1) - 2          # mall-1's northmost bus pole row
        bus.bands += MALL2_SKIP
        p.phase = bus.bands
        top = bus.top - bus.BAND * bus.bands
        for y in range(first - 6, top + 2, -6):                  # poles across the skipped band
            p.add(POLE, MALL_X - 1, y)
        inter_row(bus, *inter)
        for units, (belts, _) in zip(bands[1:], BANDS[1:]):
            if units:
                _, got = unit_row(bus, units, belts, rec, chest=chest, bars=bars, **ins)
                depots2 += got
        p2 = Plan.__new__(Plan)
        p2.__dict__.update(p.__dict__)
        p2.name = "mall-2"
        p2.description = ("Builder-supply mall, stage 2, north of mall-1 on its bus: a band of electric furnaces "
                          "(steel) and cable assemblers that start the steel and cable lanes, then two unit bands "
                          "(gear, steel, iron, circuit belts: assembler 2, fast splitters, fast undergrounds; steel, "
                          "cable, iron, copper belts: medium poles, piercing rounds). Each unit makes one item into "
                          "its own chest, with feeder machines beside it for an ingredient no belt carries. Machines "
                          "per item and chest sizes from the queue's needs per hour (bin/mall demand). agent/mall.py")
        p2.entities, p2.order = p.entities[k:], p.order[k:]
        p2.problems = list(p.problems)
    for e in (p.entities + (p2.entities if p2 else [])):
        if logistic and e.get("role") == "mall":
            # A passive provider in robot coverage: robots fetch from it, and they never put
            # anything into it (a storage chest would fill with what they take down). The bar
            # stays: the chest still caps the mall's output (2026-12-20).
            e["replace"] = True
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


# A fast splitter on the feed just past x-copper-01's depot chests: its south output is the copper
# branch to the v2 cell's copper gate a (laid by agent/cellfeed.py from BRANCH_OUT on). 44 of
# x-copper-01's 48 furnaces stood output-full: the branch takes what the mall leaves (up to the
# 900/min the belt brings).
BRANCH_AT = (165, 149)        # the splitter's north tile, on the feed belt going west
BRANCH_OUT = (164, 150)       # the branch's first tile, going west


def branch(p):
    """Turn the feed's belt at BRANCH_AT into a fast splitter facing west (tiles BRANCH_AT and the
    one south of it); the north output goes on along the feed, the south one is the branch."""
    i = p.tiles.get(BRANCH_AT)
    south = (BRANCH_AT[0], BRANCH_AT[1] + 1)
    if i is None or p.entities[i]["item"] != "transport-belt" or p.entities[i].get("dir") != "west":
        p.problems.append(f"copper branch: no west belt of the feed at {BRANCH_AT}")
        return
    if south in p.tiles or not p._can(*south):
        p.problems.append(f"copper branch: {south} is taken")
        return
    p.entities[i] = {"item": "fast-splitter", "x": BRANCH_AT[0] + 0.5, "y": BRANCH_AT[1] + 1.0, "dir": "west"}
    p.tiles[south] = i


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
    branch(p)
    p.add("underground-belt", CU_GATE, south, dir="north", ug="input")
    p.add("underground-belt", CU_GATE, out, dir="north", ug="output")
    rows = scale.GRID["crossing"]          # in, out, in, out from the corridor's south edge
    for k, dy in enumerate(rows[:-1]):     # the last piece is mall-1's gate
        p.add("underground-belt", CU_GATE, scale.GRID["y0"] + dy, dir="north", ug="input" if k % 2 == 0 else "output")
    return p


# --- reports ---------------------------------------------------------------------------------

def upgrade(item, enabled):
    """What the mall makes for a need of `item`. Assemblers and furnaces: the best researched tier
    (fewer machines for the same input: an assembler 1 or a stone furnace is a weak item no plan
    needs once the better one is researched). Belts, inserters and poles are made as the plans
    name them: their generators choose the tier by need. BETTER: piercing rounds for magazines."""
    from .layout import AUTO, SIZED, base, best
    if base(item) in AUTO | SIZED:
        item = best(item, enabled)
    better = BETTER.get(item)
    return better if better in enabled else item


def made_rates(rec, data, want, bands, near):
    """{item: per min} the units of `bands` make, each capped at its item's target."""
    got = Counter()
    for units, (belts, _) in zip(bands, BANDS):
        for u in units:
            got[u[0]] += unit_rate(rec, data, u, belts, near)
    return {i: min(r, want.get(i, 0)) for i, r in got.items()}


def band_load(rec, want, bands, got):
    """{belt item: per min} the unit bands take from their belts at the rates they make."""
    load = Counter()
    for units, (belts, _) in zip(bands, BANDS):
        items = Counter(u[0] for u in units)
        for item, n in items.items():
            share = got.get(item, 0) * n / sum(1 for b in bands for u in b if u[0] == item)
            for plate, k in plates(rec, item, share, stop=tuple(belts.values())).items():
                load[plate] += k
    return load


def inter_size(rec, data, load, near):
    """(electric furnaces, cable assemblers) for the steel and cable the unit bands take, within
    the band's width (cable first: one machine serves a whole band)."""
    steel_one = min(craft_rate(rec, data, STEEL, STEEL, FURNACE), inserter_rate(data, near) / 5)
    cable_one = min(craft_rate(rec, data, CABLE, CABLE), inserter_rate(data, "long-handed-inserter") * 2)
    cable = math.ceil(load.get(CABLE, 0) / cable_one - 1e-9)
    steel = math.ceil(load.get(STEEL, 0) / steel_one - 1e-9)
    room = INTER_WIDTH // 3
    cable = min(cable, room)
    return min(steel, room - cable), cable


def row_size(rec, data, load, near):
    """(gear assemblers, cable>circuit pairs) of mall-1 for the gears and circuits the unit
    bands take; three of each stand already (never fewer)."""
    swing = inserter_rate(data, near)
    gear_one = min(craft_rate(rec, data, GEAR, GEAR), 2 * swing / 2)       # two inserters of iron, 2 a gear
    chip_one = min(craft_rate(rec, data, CHIP, CHIP), swing, 2 * swing / 3)
    return (max(3, math.ceil(load.get(GEAR, 0) / gear_one - 1e-9)), max(3, math.ceil(load.get(CHIP, 0) / chip_one - 1e-9)))


def saved_meta():
    try:
        return json.loads((PLANS / "mall-2.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def design():
    """Everything the plan and the reports need: need, rate, targets, units."""
    from .layout import best, enabled_recipes
    from .world import World
    rec, data = recipes()
    world = World()
    enabled = enabled_recipes(world)
    for name, r in rec.items():                  # the game's table is fresher than the ratio cache
        if enabled:
            r["enabled"] = name in enabled
    names = queued_names()
    raw = plan_need(names, world.solid)
    need = Counter()
    for item, n in raw.items():
        need[upgrade(item, enabled)] += n
    rate = build_rate()
    b = budget()
    growth = b.get("growth", 1.0)
    from .extent import income
    inc = income()
    iron_cap = b.get("shares", {}).get("builders", 1.0) * inc.get(FE, 0)
    want, scale_ = targets(need, rate, growth, iron_cap, rec)
    near = best("inserter", enabled)
    first = [i for i in ALWAYS if rec.get(i, {}).get("enabled")]
    for item in first:
        opts = [unit_for(item, rec, belts) for belts, _ in BANDS]
        rates = [unit_rate(rec, data, u, belts, near) for u, (belts, _) in zip(opts, BANDS) if u]
        want[item] = max(want.get(item, 0), max(rates, default=0))
    bands, left = choose(want, rec, data, BANDS, near, first=first)
    saved = saved_rows()
    bands = keep_order(bands, saved)
    # Re-laying a band is scrap and build: the saved bands stay while every item they make is still
    # wanted (bin/mall plan --relayout lays them out anew).
    if saved and not RELAYOUT and len(saved) == len(bands) and all(want.get(norm(u)[0], 0) > 0 for r in saved for u in r):
        bands = [[norm(u) for u in r] for r in saved]
        placed = {u[0] for r in bands for u in r}
        left = [l for l in left if l[0] not in placed]
    got = made_rates(rec, data, want, bands, near)
    load = band_load(rec, want, bands, got)
    inter = inter_size(rec, data, load, near)
    rows = row_size(rec, data, load, near)
    try:                                                             # electric furnaces stand already: keep them
        stood = world.db.execute("select count(*) from entity where name = ? and x between ? and ? and y between ? and ?",
                                 (FURNACE, MALL2_WEST, MALL_X, -115, -100)).fetchone()[0]
    except Exception:
        stood = 0
    inter = (min(max(inter[0], stood), INTER_WIDTH // 3 - inter[1]), inter[1])
    if saved:                                                        # the steel band and the rows never shrink:
        old = saved_meta()                                           # what stands keeps working
        inter = tuple(max(a, b) for a, b in zip(inter, old.get("inter", inter)))
        rows = tuple(max(a, b) for a, b in zip(rows, old.get("rows", rows)))
    bars = {u[0]: bar_for(u[0], want.get(u[0], 0)) for row in bands for u in row}
    # Tiers by need: each unit's inserters for its share of its item's rate, the gear row's for
    # its share of the gears, the iron lane's belt for the plates through the gate.
    count = Counter(u[0] for row in bands for u in row)
    plain = inserter_rate(data, "inserter")
    per_unit = {i: got.get(i, 0) / n for i, n in count.items()}
    gear_iron = 2 * load.get(GEAR, 0) / rows[0]                    # iron a minute into one gear machine
    gate = Counter()
    for item, n in load.items():
        gate.update(plates(rec, item, n, stop=(FE, CU)))
    lane_tier = belt_for(gate.get(FE, 0), data, enabled)
    ins = dict(rates=per_unit, plain=plain, fast=near if near != "inserter" else None,
               gear=inserter_for(gear_iron, plain, near, 2))
    return dict(rec=rec, data=data, names=names, raw=raw, need=need, rate=rate, growth=growth, income=inc,
                iron_cap=iron_cap, want=want, scale=scale_, bands=bands, left=left, bars=bars, got=got,
                load=load, inter=inter, rows=rows, near=near, enabled=enabled, ins=ins, gate=gate,
                lane_tier=lane_tier)


def belt_for(per_min, data, enabled):
    """The lowest belt tier whose two lanes carry `per_min` (the user's rule: tiers by need)."""
    from .layout import TIER
    for name in TIER["transport-belt"][0]:
        speed = data.get("belts", {}).get(name)
        if speed and (name == "transport-belt" or name in enabled) and speed * 3600 * 8 >= per_min:
            return name
    return "transport-belt"


def print_demand(d=None):
    d = d or design()
    rec = d["rec"]
    total = sum(d["need"].values())
    print(f"{len(d['names'])} plans (queue + waiting for research), {total} items still to place "
          "(assemblers and furnaces counted as the best researched tier)")
    print(f"builders {d['rate']}/min measured x growth {d['growth']} = {d['rate'] * d['growth']:.0f} items/min wanted; "
          f"iron cap {d['iron_cap']:.0f}/min (builders' share of income {d['income'].get(FE, 0):.0f}); scale {d['scale']:.2f}")
    print(f"  {'item':28}{'need':>7}{'/hour':>8}{'made/h':>8}  units")
    where = Counter()
    for k, row in enumerate(d["bands"]):
        for u in row:
            where[(u[0], k)] += 1
    for item, n in d["need"].most_common(40):
        w = d["want"][item]
        who = ", ".join(f"{'mall-1' if k == 0 else 'mall-2 band ' + str(k)} x{c}" for (i, k), c in where.items() if i == item)
        if not who:
            why = next((l[2] for l in d["left"] if l[0] == item), "")
            who = f"hand-crafted ({why})" if why else "hand-crafted"
        print(f"  {item:28}{n:7}{w * 60:8.0f}{d['got'].get(item, 0) * 60:8.0f}  {who}")
    iron = sum(plates(rec, i, r).get(FE, 0) for i, r in d["got"].items())
    copper = sum(plates(rec, i, r).get(CU, 0) for i, r in d["got"].items())
    print(f"plates for what the units make: iron {iron:.0f}/min, copper {copper:.0f}/min")


def print_rates(d=None):
    d = d or design()
    rec, data = d["rec"], d["data"]
    load = d["load"]
    print("belt loads of the unit bands at the rates they make:")
    for item in (FE, GEAR, CHIP, CU, STEEL, CABLE):
        print(f"  {item:22}{load.get(item, 0):8.0f}/min")
    near = inserter_rate(data, d["near"])
    gear_cap = 3 * min(craft_rate(rec, data, GEAR, GEAR), 2 * near / 2)       # 3 machines, 2 inserters of iron
    chip_cap = 3 * min(craft_rate(rec, data, CHIP, CHIP), near, 2 * near / 3)  # 3 pairs, cable handed over
    steel, cable = d["inter"]
    print(f"mall-1's rows make gears {gear_cap:.0f}/min, circuits {chip_cap:.0f}/min; the steel band "
          f"{steel} electric furnaces ({steel * craft_rate(rec, data, STEEL, STEEL, FURNACE):.0f} steel/min), "
          f"{cable} cable assemblers")
    raw = Counter()
    for item, n in load.items():
        raw.update(plates(rec, item, n))
    print(f"plates at the gates: iron {d['gate'].get(FE, 0):.0f}/min, copper {d['gate'].get(CU, 0):.0f}/min; "
          f"iron lane: {d['lane_tier']} (the lowest that carries it)")


def depot_lines(depots):
    return [json.dumps({"item": item, "chest": list(chest), "stand": list(stand), "mall": True})
            for item, chest, stand in depots]


def forced(lane_tier):
    """The mall's own tier by need beyond what unit_row picks: the iron lane from the gate (and
    its tap splitters) gets the belt tier that carries the plates through the gate (bin/mall
    rates). Returns the `force` callable of Plan.apply_tiers."""
    from .layout import base, BELTS

    def force(e):
        if base(e["item"]) in BELTS and MALL_X - 1 <= math.floor(e["x"]) <= MALL_X and e["y"] > -140:
            return lane_tier if lane_tier != "transport-belt" else None
        return None
    return force


def save_plan(logistic=False, quiet=False, dry=False):
    d = design()
    p1, dep1, p2, dep2 = mall(logistic, bands=d["bands"], inter=d["inter"], bars=d["bars"], draw=not quiet, rows=d["rows"],
                              need=d["ins"])
    if not quiet:
        print(p1.picture)
    for p in (p1, p2):
        if p is None:
            continue
        p.apply_tiers(d["enabled"], force=forced(d["lane_tier"]))
        mark_replace(p, p.entities)
        print(f"{p.name}: {len(p.entities)} entities ({sum(1 for e in p.entities if e.get('replace'))} replace "
              f"what stands): {p.bill()}")
    if p1.problems:
        print("problems:\n  " + "\n  ".join(p1.problems))
        return 1
    print(f"steel band: {d['inter'][0]} electric furnaces, {d['inter'][1]} cable assemblers; "
          f"mall-1 rows: {d['rows'][0]} gear assemblers, {d['rows'][1]} circuit pairs")
    print("units per band: " + " | ".join(", ".join("<".join(u) for u in row) for row in d["bands"]))
    if d["left"]:
        print("left out: " + ", ".join(f"{i} ({why})" for i, _, why in d["left"][:12]))
    if dry:
        return 0
    print(p1.save())
    if p2:
        print(p2.save(bands=[[list(u) for u in row] for row in d["bands"]], inter=list(d["inter"]), rows=list(d["rows"])))
    from . import oil
    oil.check([p1.name] + ([p2.name] if p2 else []))
    print("config/depots.json lines (the owner puts them in place of the old mall lines):")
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
        global RELAYOUT
        RELAYOUT = "--relayout" in flags
        sys.exit(save_plan("--logistic" in flags, "-q" in flags, "--dry" in flags))
    elif cmd == "feed":
        sys.exit(save_feed("-q" in flags, "--dry" in flags))
    elif cmd == "depots":
        d = design()
        _, dep1, _, dep2 = mall(bands=d["bands"], inter=d["inter"], bars=d["bars"], rows=d["rows"], need=d["ins"])
        for line in depot_lines(dep1 + dep2):
            print(line)
    else:
        print(__doc__)
        sys.exit(2)
