"""Builder-supply malls: assemblers that make building items in bulk into depot chests (docs/mall.md).

  bin/mall demand              building items the queue still needs (build-queue + plans waiting
                               for research, less what stands), the mall's target rate for each
                               and who makes it
  bin/mall plan [--dry] [-q] [--relayout] [--depot]
                               plans/mall-1.json (gear, pipe and circuit rows) and plans/mall-2.json
                               (steel and cable band, stone drills, unit bands on both sides of the
                               bus), sized from `demand`; what stands of ours in the way is mined
                               first (replace). Chests are passive providers inside a roboport's
                               logistic area (--depot: iron chests for walking builders)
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
PIPE, STONE = "pipe", "stone"
POLE = "small-electric-pole"         # layout saves it as the best researched pole (layout.TIER_CHAINS)
FURNACE = "electric-furnace"         # steel and bricks: no fuel belt reaches the mall
CHEST = "passive-provider-chest"     # robots fetch from it and never put anything in

# --- ground (not sizes: where things stand) ------------------------------------------------
# One bus in the south of slot W (docs/scale.md), lanes three tiles apart from MALL_X east, in
# the order of LANES. Iron and copper come in at the gates (y = GATE_Y); every other lane is
# started by a row of the mall itself. Bands (12 rows each) go north from the gates:
#   0     gear assemblers and, west of them on the same iron belt, pipe assemblers
#   1, 2  cable > circuit pairs
#   3     electric furnaces (steel) and cable assemblers
#   4     west: drills on the stone patch beside the bus (the stone lane starts here);
#         east: a unit band
#   5..7  unit bands, units on both sides of the bus
# North of band 7 runs oil2-ne-well's pipe (y = -140): no more bands.
# A unit band has four belts, the same four on both sides; every unit makes one item into its
# own chest. Robots take from a chest only inside a roboport's logistic area (LOGISTIC tiles
# from its centre), so a unit stands only where its chest is covered (Side). West of the bus
# that is x >= 138 today; east of it everything to x = 234 (robots-mall's six ports).
MALL_X, MALL_WEST = 150, 104
MALL_BAR = 4   # stacks a chest takes when no rate is known
LANES = (FE, CU, GEAR, CHIP, STEEL, CABLE, PIPE, STONE)
MALL2_WEST = 119         # west of it stand oil-refinery-2 and its pipes (unit bands 5..7)
EAST_X = MALL_X + 3 * len(LANES)      # first tile of the units east of the bus
EAST_END = 240           # robots-ring-04's roboport column (x 244..247) and its poles
LOGISTIC = 25            # tiles from a roboport's centre its logistic area reaches (50 x 50)
# The mall's ground (x1, y1, x2, y2): whatever of ours stands here on no other plan's tile is
# laid over (the bands are re-laid as the units change); other plans keep their tiles.
MALL_GROUND = (MALL_WEST, -140, EAST_END + 1, -36)
GEAR_BAND, INTER_BAND, STONE_BAND = 0, 3, 4
# Unit bands: (band, sides with units, lanes that do not reach it, the east side's top row from
# the band's top, lanes that can only be north belts there). The east side stands one row north
# of the west side (unit_band). Band 4 is special ground: the patch takes its west side, the stone
# lane starts in its middle, and robots-mall's roboport (163,-99) stands in the rows where its
# east branches would leave the bus; so its east side stands five rows south, and iron and
# copper (already tapped by band 3 on those rows) can only be its north belts.
# Band 5: power-tie-206-m102's big pole (166..167, -104..-103) stands where the cable and pipe
# lanes would be tapped for south belts.
UNIT_BANDS = ((4, ("east",), (STONE,), 5, (FE, CU)), (5, ("west", "east"), (), -1, (CABLE, PIPE)),
              (6, ("west", "east"), (), -1, ()), (7, ("west", "east"), (), -1, ()))
# The four belts of a unit band: every machine reaches all of them (pitch 4, see lay_unit). The
# near ones (N1, S1) are reached by plain or fast inserters, the far ones (N2, S2) by long-handed
# ones. N1's lane stands east of N2's and S2's east of S1's (arrange).
U0_BELTS = {"N1": CHIP, "N2": GEAR, "S2": CU, "S1": FE}
B1_BELTS = {"N1": STEEL, "N2": GEAR, "S2": CHIP, "S1": FE}
B2_BELTS = {"N1": CABLE, "N2": STEEL, "S2": CU, "S1": FE}
MALL2_BELTS = U0_BELTS
INTER_WIDTH = MALL_X - 4 - MALL_WEST + 1      # the steel-and-cable band
# Items the mall makes in place of a weaker one once the better one's recipe is enabled (beyond
# the drop-in tiers of layout.TIER_CHAINS): turrets are filled with piercing rounds.
BETTER = {"firearm-magazine": "piercing-rounds-magazine"}
# Items that get one unit whatever the queue says: the turrets' ammunition is fetched by the
# quartermaster's haulers (agent/quartermaster.py), not counted in any plan.
ALWAYS = ("piercing-rounds-magazine",)
# Needs no unit is made for, and why (bin/mall demand prints it).
NOT_MADE = {"coal": "mined, not made", "rocket-silo": "needs fluids (concrete, electric engines)"}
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
         "medium-electric-pole": 50, "piercing-rounds-magazine": 200, "steel-furnace": 50,
         "stone-wall": 100, "rail": 100, "burner-inserter": 50, "boiler": 50, "pumpjack": 20,
         "cargo-wagon": 5, "locomotive": 5, "pump": 50, "big-electric-pole": 50, "chemical-plant": 10,
         "steel-chest": 50, "storage-tank": 10, "electric-furnace": 50, "roboport": 10,
         "storage-chest": 50, "small-electric-pole": 50}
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


def smelted(rec, recipe):
    """A recipe a furnace makes (steel, bricks): as a feeder it stands in an electric furnace."""
    return "smelting" in (rec[recipe].get("categories") or ())


def machine_of(rec, recipe, machine=AM2):
    return FURNACE if smelted(rec, recipe) else machine


def unit_for(item, rec, belts, can=("crafting", "advanced-crafting"), depth=2):
    """How a unit machine makes `item` from its band's belts: (item,) when every ingredient is
    on a belt, (item, feeder, ...) when one ingredient is made by a feeder machine beside it
    (which may have a feeder of its own, `depth` feeders at most; a feeder may be an electric
    furnace: steel from iron, bricks from stone), None when it cannot (wood, fluids, two
    ingredients missing, a chain too long)."""
    def ok(r, feeder):
        if not r or not r["enabled"] or r["fluids"]:
            return False
        cats = set(r["categories"] or ["crafting"])
        return bool(cats & set(can)) or (feeder and "smelting" in cats and rec.get(FURNACE, {}).get("enabled", True))

    on = set(belts.values())
    chain = [item]
    while True:
        r = rec.get(chain[-1])
        if not ok(r, len(chain) > 1):
            return None
        missing = [i for i, _ in r["ingredients"] if i not in on]
        if not missing:
            return tuple(chain)
        if len(missing) > 1 or len(chain) > depth or missing[0] in chain:
            return None
        chain.append(missing[0])


def arrange(lanes, use=None, north_only=()):
    """Four lanes as a band's belts {"N1", "N2", "S1", "S2"}: N1's lane east of N2's and S2's east
    of S1's. With units on both sides of the bus the west branch of N2 and the east branch of N1
    share a row (and so do west S1 and east S2, see unit_band): they must run apart, not through
    each other. The two lanes the units take most of (`use`: {lane: weight}) go on the near
    belts where that fits. `north_only` lanes are never south belts. None when no arrangement
    does that."""
    use = use or {}
    a, b, c, d = sorted(lanes, key=LANES.index)
    options = [{"N2": a, "N1": b, "S1": c, "S2": d}, {"N2": a, "N1": d, "S1": b, "S2": c},
               {"N2": c, "N1": d, "S1": a, "S2": b}, {"N2": b, "N1": c, "S1": a, "S2": d},
               {"N2": b, "N1": d, "S1": a, "S2": c}, {"N2": a, "N1": c, "S1": b, "S2": d}]
    options = [o for o in options if o["S1"] not in north_only and o["S2"] not in north_only]
    return max(options, key=lambda o: use.get(o["N1"], 0) + use.get(o["S1"], 0)) if options else None


def pick_belts(want, rec, bands, room=None, north_only=None, rounds=3):
    """The four lanes of every unit band (`bands`: [lanes that reach it]) so that, in this order,
    as many wanted items as possible can be made somewhere, as few as possible are left without
    room (`room`: [tiles per band]; each item one unit, in the band that makes it narrowest) and
    the units are as narrow as possible. Band by band the best set against the others, a few
    rounds. Returns [belts per band]."""
    from itertools import combinations
    items = sorted((i for i, n in want.items() if n > 0), key=lambda i: -want[i])
    room = room or [10 ** 6] * len(bands)
    north_only = north_only or [()] * len(bands)
    wide = {}

    def widths(combo):
        if combo not in wide:
            belts = dict(zip(("N1", "N2", "S1", "S2"), combo))
            wide[combo] = {i: width_of(u) for i in items for u in [unit_for(i, rec, belts)] if u}
        return wide[combo]

    def score(chosen):
        left = list(room)
        made = over = total = 0
        for i in items:
            opts = sorted((widths(c)[i], -left[k], k) for k, c in enumerate(chosen) if c and i in widths(c))
            if not opts:
                continue
            made += 1
            fit = next(((w, k) for w, _, k in opts if left[k] >= w), None)
            if fit:
                left[fit[1]] -= fit[0]
                total += fit[0]
            else:
                over += 1
        return made, -over, -total

    chosen = [None] * len(bands)
    for _ in range(rounds):
        for k, lanes in enumerate(bands):
            combos = [c for c in combinations(sorted(lanes, key=LANES.index), 4) if arrange(c, north_only=north_only[k])]
            chosen[k] = max(combos, key=lambda c: (score(chosen[:k] + [c] + chosen[k + 1:]), [-LANES.index(x) for x in c]))
    out = []
    for k, combo in enumerate(chosen):
        use = Counter()
        for i in widths(combo):
            for ing, n in rec[i]["ingredients"]:
                use[ing] += n * want[i]
        out.append(arrange(combo, use, north_only[k]))
    return out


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
        limits = [craft_rate(rec, data, item, item, machine_of(rec, item))]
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


class Room:
    """Room for units in a band: a plain width (tests), see Side for ground with things on it."""

    def __init__(self, width):
        self.left = width
        self.at = []          # one entry per unit taken

    def size(self):
        return self.left

    def take(self, width):
        if self.left < width:
            return False
        self.left -= width
        self.at.append(None)
        return True


class Side(Room):
    """One side of a unit band on real ground: `free` are the columns where all nine rows of the
    band are clear, `chest_ok` the columns where a chest is inside a roboport's logistic area.
    Units are packed from the bus outward; `at` records each unit's west column."""

    def __init__(self, free, chest_ok, outward):
        self.free, self.chest_ok, self.outward = set(free), set(chest_ok), outward
        self.at = []

    def size(self):
        return len(self.free)

    def fits(self, x, width):
        return all(x + i in self.free for i in range(width)) and x + width - 1 in self.chest_ok

    def take_at(self, x, width):
        if not self.fits(x, width):
            return False
        self.free.difference_update(range(x, x + width))
        self.at.append(x)
        return True

    def take(self, width):
        if not self.free:
            return False
        xs = range(min(self.free), max(self.free) - width + 2)
        return any(self.take_at(x, width) for x in (xs if self.outward > 0 else reversed(xs)))


def choose(want, rec, data, bands, near="inserter", made_elsewhere=None, first=()):
    """Units for the unit bands: every wanted item the belts of some band can make gets one
    unit, then more units go to the item with the largest shortfall while a band has room.
    Items only one band can make are placed first. `bands` is [(belts, width or Room)]. Returns
    ([[unit, ...] per band], left out [(item, short, why)])."""
    made_elsewhere = made_elsewhere or {}
    room = [w if isinstance(w, Room) else Room(w) for _, w in bands]
    out, left, todo = [[] for _ in bands], [], []
    for item in sorted(want, key=lambda i: -want[i]):
        short = want[item] - made_elsewhere.get(item, 0)
        if short <= 0:
            continue
        opts = [(k, u) for k, (belts, _) in enumerate(bands) for u in [unit_for(item, rec, belts)] if u]
        if not opts:
            left.append((item, round(short, 2), NOT_MADE.get(item) or why_not(item, rec)))
            continue
        todo.append([item, short, opts])
    worth = {t[0]: hand_seconds(rec, t[0]) for t in todo}
    # items the fewest bands can make before the others, then hand-crafting time saved
    todo.sort(key=lambda t: (t[0] not in first, len(t[2]), -want[t[0]] * worth[t[0]]))

    def place(t):
        for k, u in sorted(t[2], key=lambda o: (width_of(o[1]), -room[o[0]].size())):   # the narrowest unit, the emptiest band
            if room[k].take(width_of(u)):
                out[k].append(u)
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
            left.append((t[0], round(t[1], 2), "no room for more"))
    for k in range(len(out)):                        # one item's units side by side (plain rooms: no columns kept)
        if type(room[k]) is Room:
            order = {u: n for n, u in enumerate(dict.fromkeys(out[k]))}
            out[k].sort(key=lambda u: order[u])
    return out, left


def why_not(item, rec, lanes=LANES):
    """Why no band can make `item`, in a few words (bin/mall demand)."""
    r = rec.get(item)
    if not r:
        return "no recipe"
    if not r["enabled"]:
        return "not researched"
    if r["fluids"]:
        return "needs " + ", ".join(r["fluids"])
    seen, todo, raw = set(), [item], []
    while todo:
        it = todo.pop()
        q = rec.get(it)
        if it in lanes or it in seen:
            continue
        seen.add(it)
        if not q or q["fluids"] or not q["enabled"]:
            raw.append(it)
            continue
        todo += [i for i, _ in q["ingredients"]]
    raw = [i for i in raw if i != item]
    return ("no lane for " + ", ".join(sorted(raw))) if raw else "more than one ingredient off the belts"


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


def lay_unit(p, cx, y, unit, belts, used, rec, chest=CHEST, bar=MALL_BAR, machine=AM2, rate=0, plain=0,
             fast="fast-inserter"):
    """One unit with its west column at cx in a band whose top row is y (see unit_band): the
    machines of the chain (deepest feeder first), their belt inserters, poles, the hand-over
    inserters and the chest. Returns (item, chest centre, stand centre)."""
    line = list(reversed(unit))                 # the deepest feeder first, the product last
    flows = list(reversed(chain_flows(rec, unit, rate)))
    for k, recipe in enumerate(line):
        mx = cx + 4 * k
        m = machine_of(rec, recipe, machine)
        p.add(m, mx, y + 3, **({} if m == FURNACE else {"recipe": recipe}))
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
    p.add(chest, end, y + 4, bar=bar, role="mall")
    return unit[0], (end + 0.5, y + 4.5), (end + 0.5, y + 3.5)


def tap_east(bus, item, line_y):
    """Split `item` off its lane for a branch east along row line_y: Bus.tap mirrored. The splitter
    stands on the lane and the tile east of it, so it can follow a west tap's splitter on the row
    south of it (one splitter feeding the next). Returns the branch's first tile; the caller
    routes it once every splitter of the band stands (a branch dives under the ones in its way)."""
    p = bus.p
    x = bus.lanes[item][0]
    bus.extend(item, line_y + 2)
    p.held.discard((x, line_y + 1))
    p.add("splitter", x, line_y + 1, dir="north")
    bus.lanes[item][1] = line_y
    return x + 1, line_y


def tap_west(bus, item, line_y):
    """Bus.tap without its belt: the splitter on the lane and the tile west of it. Returns the
    branch's first tile."""
    p = bus.p
    x = bus.lanes[item][0]
    bus.extend(item, line_y + 2)
    p.held.discard((x, line_y + 1))
    p.add("splitter", x - 1, line_y + 1, dir="north")
    bus.lanes[item][1] = line_y
    return x - 1, line_y


def unit_band(bus, belts, rec, west=(), east=(), chest=CHEST, bars=None, machine=AM2, rates=None, plain=0,
              fast="fast-inserter", east_dy=-1):
    """A unit band: units on one or both sides of the bus, each ending in its own chest.
    `west` and `east` are [(west column, unit)].

        y      N2  far north belt          one machine (5 wide):   P > c
        y+1    N1  near north belt         with a feeder (9):      F > P > c
        y+2    inserters for N1 (x), N2 (x+1), pole (x+2) over each machine
        y+3..5 machines; between them, on y+4, an inserter east and the chest
        y+6    inserters for S1 (x), S2 (x+1), pole (x+2) under each machine
        y+7    S1  near south belt
        y+8    S2  far south belt
    A machine gets the inserter of a belt only if its recipe takes that belt's item; a near
    inserter is a fast one only where the unit's rate (`rates`: {item: per min of one unit})
    needs more than `plain` items a minute. P makes the item; F (feeder) makes the one
    ingredient that is not on a belt and hands it to P; a feeder may have a feeder of its own
    (G > F > P > c, 13 wide).
    The east side is the same layout one row further north (`east_dy` rows from the band's top):
    a lane's east branch leaves by a splitter on the row north of its west branch's splitter
    (tap_east), so both sides take from the same four lanes in one band.
    Returns (top row, [(item, chest centre, stand centre)])."""
    p = bus.p
    y = bus.top - bus.BAND * bus.bands
    bus.bands += 1
    p.phase = bus.bands
    depots, taps = [], []
    for side, placed, top in (("west", west, y), ("east", east, y + east_dy)):
        placed = [(x, norm(u)) for x, u in placed]
        if not placed:
            continue
        used = {lane for lane, item in belts.items()
                for _, u in placed for r in u if any(i == item for i, _ in rec[r]["ingredients"])}
        for x, u in placed:
            depots.append(lay_unit(p, x, top, u, belts, used, rec, chest, (bars or {}).get(u[0], MALL_BAR), machine,
                                   (rates or {}).get(u[0], 0), plain, fast))
        lo, hi = min(x for x, _ in placed), max(x + width_of(u) - 1 for x, u in placed)
        rows = {"N2": top, "N1": top + 1, "S1": top + 7, "S2": top + 8}
        pole_xs = sorted(x + 4 * k + 2 for x, u in placed for k in range(len(u)))
        edge = [bus.row_east + 3] if side == "west" else [min(l[0] for l in bus.lanes.values()) + 3 * len(bus.lanes) - 4]
        for a, b in zip(sorted(pole_xs + edge), sorted(pole_xs + edge)[1:]):      # a gap in the row: link it
            for x in range(a + 6, b, 6):
                p.add(POLE, x, top + 2, optional=True)
        taps += [(rows[lane], side, belts[lane], lo, hi) for lane in used]
    branches = []
    for line, side, item, lo, hi in sorted(taps, key=lambda t: (-t[0], t[1] == "east")):     # south first; west before east
        if side == "west":
            branches.append((tap_west(bus, item, line), lo, "west"))
        else:
            branches.append((tap_east(bus, item, line), hi, "east"))
    for start, end, way in branches:         # every splitter of the band stands: a branch dives under the ones in its way
        p.route(start, (end, start[1]), last=way, straight=True)
    bus._poles(y)
    return y, depots


def unit_row(bus, units, belts, rec, chest="iron-chest", bars=None, machine=AM2, rates=None, plain=0,
             fast="fast-inserter"):
    """A unit band with units on the west side only, side by side from the bus west."""
    units = [norm(u) for u in units]
    x = bus.row_east - sum(width_of(u) for u in units) + 1
    west = []
    for u in units:
        west.append((x, u))
        x += width_of(u)
    return unit_band(bus, belts, rec, west=west, chest=chest, bars=bars, machine=machine, rates=rates, plain=plain,
                     fast=fast)


def lane_x(bus, item):
    """The column of `item`'s lane: its place in LANES, three tiles a lane from the first one."""
    return min(l[0] for l in bus.lanes.values()) + 3 * LANES.index(item)


def product(bus, row, lane, item, y):
    """A row's product belt east to the lane of `item`."""
    keep, x = bus.next_x, lane_x(bus, item)
    bus.next_x = x
    bus._product(row, lane, item, 0, "start", y)
    if keep != x:          # out of turn: the next row's lane is still the one it was
        bus.next_x = keep


def inter_row(bus, steel, cable):
    """The band that makes the unit bands' steel and cable lanes: `steel` electric furnaces (iron
    from N1, steel out on S1) and, east of them, `cable` assemblers (copper from N2, cable out on
    S2). Returns the band's top row."""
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
        product(bus, fr, "S1", STEEL, y)
    if cr:
        product(bus, cr, "S2", CABLE, y)
    bus._poles(y)
    return y


def pipe_row(bus, y, gears, pipes, near="inserter"):
    """Pipe assemblers west of the gear row in its band (top row y), on the gear row's iron belt
    (N1, two inserters each); pipes leave on S2 under the gear machines and start the pipe lane."""
    p = bus.p
    if not pipes:
        return
    xg = bus.row_east - 3 * gears + 1
    row = p.machine_row(xg - 3 * pipes, y, pipes, AM2, PIPE, {"N1": ("in", FE), "S2": ("out", PIPE)}, near=near,
                        double=("N1",))
    p.held.difference_update((row.x + i, y + 1) for i in range(row.width))
    p.route((xg - 1, y + 1), (row.x, y + 1), last="west", straight=True)
    product(bus, row, "S2", PIPE, y)


def stone_band(bus, drills):
    """Band STONE_BAND, west side: electric drills on the stone patch beside the bus, on both
    sides of a belt that runs east under the lanes and starts the stone lane. `drills` is how
    many the units' stone takes; Plan.mine_band sets them in fours and leaves out any with too
    little ore under it. Returns (top row, drills placed)."""
    p = bus.p
    y = bus.top - bus.BAND * bus.bands
    bus.bands += 1
    p.phase = bus.bands
    n = 0
    if drills:
        belt_y = y + 3
        ore = [x for (x, yy), (name, _) in p.world.ore.items()
               if name == STONE and MALL_WEST <= x < MALL_X - 2 and belt_y - 4 <= yy <= belt_y + 4]
        if ore:
            x1 = max(min(ore), MALL_X - 3 - 7 * math.ceil(drills / 4))      # the units next to the bus
            n, end = p.mine_band(STONE, belt_y, x1, x1 + 7 * math.ceil(drills / 4) - 1)
        if n:
            p.route((end[0] + 1, belt_y), (lane_x(bus, STONE) - 1, belt_y), straight=True)
            keep = bus.next_x
            bus.next_x = lane_x(bus, STONE)
            bus.lane(STONE, belt_y)
            bus.next_x = keep
        else:
            p.problems.append(f"stone: no drill fits on the patch west of the bus at y = {belt_y}")
    bus._poles(y)
    return y, n


def gate_pieces(p, gates):
    """The first belt of each gate becomes the last underground of the corridor crossing."""
    for gx in gates:
        for e in p.entities:
            if e["item"] == "transport-belt" and (math.floor(e["x"]), math.floor(e["y"])) == (gx, _gate_y()):
                e.update(item="underground-belt", ug="output", dir="north")


def _gate_y():
    from . import scale
    return scale.GATE_Y


def hands(plans):
    """Problems: an inserter of the mall whose pick-up or drop tile nothing of the mall stands on
    (a unit that slid onto a dive of its belt, a machine that was not placed)."""
    from .layout import STEP
    at = {}
    for p in plans:
        for e in p.entities:
            for c in p.footprint(e):
                at[c] = e["item"]
    out = []
    for p in plans:
        for e in p.entities:
            if "drop" not in e:
                continue
            reach = 2 if e["item"] == "long-handed-inserter" else 1
            dx, dy = STEP[e["drop"]]
            x, y = math.floor(e["x"]), math.floor(e["y"])
            for what, c in (("drops on", (x + dx * reach, y + dy * reach)), ("picks from", (x - dx * reach, y - dy * reach))):
                if c not in at:
                    out.append(f"{e['item']} at {x},{y} {what} nothing at {c}")
    return out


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


def mall(logistic=True, bands=None, inter=(0, 0), bars=None, draw=False, rows=(3, 3), need=None, belts=None,
         pipes=0, drills=0):
    """mall-1 and mall-2 on one bus. `bands` is one {"west": [(x, unit)], "east": [(x, unit)]} per
    unit band of UNIT_BANDS and `belts` its four belts; `inter` = (electric furnaces, cable
    assemblers), `rows` = (gear assemblers, circuit pairs) of the intermediate rows (they grow
    west, the standing machines keep their place), `pipes` the pipe assemblers, `drills` the
    stone drills. Returns (mall-1 Plan, mall-1 depots, mall-2 Plan or None, mall-2 depots).
    `need` picks the inserter tiers: {"rates": {item: per min of one unit}, "plain": one plain
    inserter's items a minute, "fast": the faster tier, "gear": the gear row's near inserter}."""
    need = need or {}
    ins = dict(rates=need.get("rates"), plain=need.get("plain", 0), fast=need.get("fast", "fast-inserter"))
    from . import scale
    from .layout import Bus, Plan
    chest = CHEST if logistic else "iron-chest"
    bands = list(bands or [])
    belts = list(belts or [])
    rec, _ = recipes()
    p = Plan("mall-1", "Builder-supply mall, stage 1, south part of v2 slot W: own bus "
             f"(iron x={MALL_X}, copper x={MALL_X + 3}, gates at y={scale.GATE_Y}), gear assemblers (and pipe "
             "assemblers on their iron belt) and cable>circuit pairs making the gear, pipe and circuit lanes. "
             "Iron joins the iron lane from the side (x-east-trunk's belt B); the copper gate is the last piece "
             "of the crossing under the trunk and the rail corridor that mall-feed brings. agent/mall.py",
             reserve=[q.stem for q in PLANS.glob("*.json") if not q.stem.startswith("mall-")],
             adopt=[MALL_GROUND])          # scrap and build: what stands of ours here is mined first (mark_replace)
    bus = Bus(p, MALL_X, top=scale.GATE_Y - 15, row_east=MALL_X - 4)
    bus.lane(FE, scale.GATE_Y)
    bus.lane(CU, scale.GATE_Y)
    y0 = bus.row(GEAR, rows[0], {"N1": FE}, GEAR, AM2, stock=0, double=("N1",), near=need.get("gear", "inserter"))
    pipe_row(bus, y0, rows[0], pipes, near=need.get("gear", "inserter"))
    bus.row(CHIP, rows[1], {"S1": FE}, CHIP, AM2, stock=0, feeder={"recipe": CABLE, "inputs": {"N1": CU}})
    p.phase = 0
    # Power from the trunk's pole row (east-iron-1), 7 tiles at most between poles; y = -33 is
    # the corridor's middle row (docs/scale.md), clear of the tracks at -36..-35 and -32..-31.
    for y in (scale.GATE_Y - 6, scale.GATE_Y, scale.GATE_Y + 4, scale.TRUNK_POLE_Y):
        p.add(POLE, MALL_X - 1, y)
    gate_pieces(p, [CU_GATE])
    k = len(p.entities)
    p2, depots2 = None, []
    if any(b.get("west") or b.get("east") for b in bands) or any(inter):
        while bus.bands < INTER_BAND:
            bus.bands += 1
            bus._poles(bus.top - bus.BAND * (bus.bands - 1))
        inter_row(bus, *inter)
        by_band = {slot[0]: (b, bl, slot[3]) for slot, b, bl in zip(UNIT_BANDS, bands, belts)}
        while bus.bands <= max(by_band, default=-1):
            n = bus.bands
            west, east = [], []
            if n in by_band:
                west, east = by_band[n][0].get("west", []), by_band[n][0].get("east", [])
            if n == STONE_BAND:
                stone_band(bus, drills)
                bus.bands -= 1                                     # the band's east side is a unit band
                west = []
            if west or east:
                _, got = unit_band(bus, by_band[n][1], rec, west=west, east=east, chest=chest, bars=bars,
                                   east_dy=by_band[n][2], **ins)
                depots2 += got
            else:
                bus.bands += 1
                bus._poles(bus.top - bus.BAND * (bus.bands - 1))
        p2 = Plan.__new__(Plan)
        p2.__dict__.update(p.__dict__)
        p2.name = "mall-2"
        p2.description = ("Builder-supply mall, stage 2, north of mall-1 on its bus: a band of electric furnaces "
                          "(steel) and cable assemblers that start the steel and cable lanes, drills on the stone "
                          "patch beside the bus (stone lane), then unit bands with units on both sides of the bus "
                          "where a roboport's logistic area covers their chests. Each unit makes one item into its "
                          "own passive provider chest, with feeder machines beside it for an ingredient no belt of "
                          "its band carries (an electric furnace for steel or bricks). Belts per band, machines per "
                          "item and chest sizes from the queue's needs per hour (bin/mall demand). agent/mall.py")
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
    return p, [], p2, depots2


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
    from .expand import splice
    from .pyfeed import taps_into   # pyfeed's taps survive a regeneration (v2-feed-bus-copper-1)
    for tl, d, prio in taps_into("mall-feed"):
        p.entities, msgs = splice(p.entities, tl, d, prio, tiles=p.tiles)
        p.problems += [f"the tap at {tl} for agent/pyfeed.py no longer fits: {m}" for m in msgs]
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


def made_rates(rec, data, want, placed, belts, near):
    """{item: per min} the placed units [(band index, side, x, unit)] make, each item capped at its target."""
    got = Counter()
    for k, _, _, u in placed:
        got[u[0]] += unit_rate(rec, data, u, belts[k], near)
    return {i: min(r, want.get(i, 0)) for i, r in got.items()}


def band_load(rec, placed, belts, got):
    """{lane item: per min} the units take from their belts at the rates they make."""
    load = Counter()
    count = Counter(u[0] for _, _, _, u in placed)
    for k, _, _, u in placed:
        for plate, n in plates(rec, u[0], got.get(u[0], 0) / count[u[0]], stop=tuple(belts[k].values())).items():
            load[plate] += n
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


def ports(world):
    """Centres of the roboports that stand (runtime/world.db)."""
    try:
        return world.db.execute("select x, y from entity where name = 'roboport' and force = 'player'").fetchall()
    except Exception:
        return []


def covered(x, y, ports_):
    return any(abs(px - x) <= LOGISTIC and abs(py - y) <= LOGISTIC for px, py in ports_)


def sides(probe, ports_, top0):
    """[(index in UNIT_BANDS, side, Side)]: the ground of every side of every unit band. A column
    is free when all nine rows of the band are (probe: a Plan with the mall's reservations)."""
    out = []
    for k, (band, which, _, east_dy, _) in enumerate(UNIT_BANDS):
        y = top0 - 12 * band
        for side in which:
            top, x1, x2, outward = (y, MALL2_WEST, MALL_X - 4, -1) if side == "west" else (y + east_dy, EAST_X, EAST_END, 1)
            free = [x for x in range(x1, x2 + 1) if all(probe._can(x, r) for r in range(top, top + 9))]
            ok = [x for x in free if covered(x + 0.5, top + 4.5, ports_)]
            out.append((k, side, Side(free, ok, outward)))
    return out


def design():
    """Everything the plan and the reports need: need, rate, targets, belts and units per band."""
    from . import scale
    from .layout import Plan, best, enabled_recipes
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
    lanes = [[l for l in LANES if l not in slot[2]] for slot in UNIT_BANDS]
    north = [slot[4] for slot in UNIT_BANDS]
    first = [i for i in ALWAYS if rec.get(i, {}).get("enabled")]
    for item in first:                           # one unit's worth whatever the queue says
        rates = [unit_rate(rec, data, u, bl, near) for bl in (arrange(c) for c in _combos(lanes[-1]))
                 for u in [unit_for(item, rec, bl)] if len(u or ()) == 1 or (u and not smelted(rec, u[1]))]
        want[item] = max(want.get(item, 0), max(rates, default=0))
    # Belts: the saved ones while they still make everything a fresh choice would (re-laying a
    # band is scrap and build); bin/mall plan --relayout chooses anew.
    old = {} if RELAYOUT else saved_meta()

    def makes(bl):
        return {i for i, n in want.items() if n > 0 and any(unit_for(i, rec, x) for x in bl)}
    probe = Plan("mall-1", reserve=[q.stem for q in PLANS.glob("*.json") if not q.stem.startswith("mall-")],
                 adopt=[MALL_GROUND], world=world)
    ground = sides(probe, ports(world), scale.GATE_Y - 15)
    index = {(k, side): n for n, (k, side, _) in enumerate(ground)}
    room = [sum(g[2].size() for g in ground if g[0] == k) for k in range(len(lanes))]
    belts = pick_belts(want, rec, lanes, room, north)
    kept = old.get("belts")
    if (kept and len(kept) == len(lanes) and all(set(k.values()) <= set(l) for k, l in zip(kept, lanes))
            and makes(kept) >= makes(belts)):
        belts = kept
    # Units that stand in the saved plan stay where they are while their item is wanted, their
    # band's belts still make them the same way and their ground is still free.
    placed, already = [], Counter()
    for k, side, x, u in (old.get("placed") or []) if belts == kept else []:
        u = norm(u)
        if (k, side) in index and want.get(u[0], 0) > 0 and unit_for(u[0], rec, belts[k]) == u \
                and ground[index[(k, side)]][2].take_at(x, width_of(u)):
            placed.append((k, side, x, u))
            already[u[0]] += unit_rate(rec, data, u, belts[k], near)
    taken = [len(g[2].at) for g in ground]
    rows_, left = choose(want, rec, data, [(belts[k], room) for k, _, room in ground], near, made_elsewhere=already,
                         first=first)
    for (k, side, room), units, n in zip(ground, rows_, taken):
        placed += [(k, side, x, u) for x, u in zip(room.at[n:], units)]
    placed.sort(key=lambda t: (t[0], t[1], t[2]))
    got = made_rates(rec, data, want, placed, belts, near)
    load = band_load(rec, placed, belts, got)
    inter = inter_size(rec, data, load, near)
    rows = row_size(rec, data, load, near)
    pipe_one = min(craft_rate(rec, data, PIPE, PIPE), 2 * inserter_rate(data, near), inserter_rate(data, "long-handed-inserter"))
    pipes = math.ceil(load.get(PIPE, 0) / pipe_one - 1e-9)
    drill_one = 60 * data["machines"]["electric-mining-drill"]["speed"] / data.get("mining", {}).get(STONE, 1) \
        * (1 + data.get("force", {}).get("mining_productivity", 0))
    drills = math.ceil(load.get(STONE, 0) / drill_one - 1e-9)
    if old:                                                          # rows never shrink: what stands keeps working
        inter = tuple(max(a, b) for a, b in zip(inter, old.get("inter", inter)))
        rows = tuple(max(a, b) for a, b in zip(rows, old.get("rows", rows)))
        pipes, drills = max(pipes, old.get("pipes", 0)), max(drills, old.get("drills", 0))
    count = Counter(u[0] for _, _, _, u in placed)
    bars = {i: bar_for(i, want.get(i, 0), CHEST) for i in count}
    # Tiers by need: each unit's inserters for its share of its item's rate, the gear row's for
    # its share of the gears, the iron lane's belt for the plates through the gate.
    plain = inserter_rate(data, "inserter")
    per_unit = {i: got.get(i, 0) / n for i, n in count.items()}
    gear_iron = 2 * load.get(GEAR, 0) / rows[0]                    # iron a minute into one gear machine
    gate = Counter()
    for item, n in load.items():
        gate.update(plates(rec, item, n, stop=(FE, CU, STONE)))
    lane_tier = belt_for(gate.get(FE, 0), data, enabled)
    ins = dict(rates=per_unit, plain=plain, fast=near if near != "inserter" else None,
               gear=inserter_for(gear_iron, plain, near, 2))
    return dict(rec=rec, data=data, names=names, raw=raw, need=need, rate=rate, growth=growth, income=inc,
                iron_cap=iron_cap, want=want, scale=scale_, placed=placed, belts=belts, left=left, bars=bars, got=got,
                load=load, inter=inter, rows=rows, pipes=pipes, drills=drills, near=near, enabled=enabled, ins=ins,
                gate=gate, lane_tier=lane_tier, ports=ports(world))


def _combos(lanes):
    from itertools import combinations
    return combinations(lanes, 4)


def bands_of(placed):
    """design()'s units as mall() takes them: one {"west": [(x, unit)], "east": [...]} per unit band."""
    out = [{"west": [], "east": []} for _ in UNIT_BANDS]
    for k, side, x, u in placed:
        out[k][side].append((x, u))
    return out


def lay(d, logistic=True, draw=False):
    return mall(logistic, bands=bands_of(d["placed"]), belts=d["belts"], inter=d["inter"], bars=d["bars"], draw=draw,
                rows=d["rows"], need=d["ins"], pipes=d["pipes"], drills=d["drills"])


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
    print(f"  {'item':28}{'need':>7}{'/hour':>8}{'made/h':>8}{'chest':>7}  units")
    where = Counter((u[0], UNIT_BANDS[k][0], side) for k, side, _, u in d["placed"])
    hand = 0
    for item, n in d["need"].most_common(60):
        w = d["want"][item]
        who = ", ".join(f"band {band} {side} x{c}" for (i, band, side), c in sorted(where.items()) if i == item)
        if not who:
            why = next((l[2] for l in d["left"] if l[0] == item), "")
            who = f"hand-crafted ({why})" if why else "hand-crafted"
            hand += 1
        bar = d["bars"].get(item)
        cap = f"{bar * STACK.get(item, 50)}" if bar else "-"
        print(f"  {item:28}{n:7}{w * 60:8.0f}{d['got'].get(item, 0) * 60:8.0f}{cap:>7}  {who}")
    iron = sum(plates(rec, i, r).get(FE, 0) for i, r in d["got"].items())
    copper = sum(plates(rec, i, r).get(CU, 0) for i, r in d["got"].items())
    print(f"{hand} items hand-crafted; plates for what the units make: iron {iron:.0f}/min, copper {copper:.0f}/min")
    print("belts per unit band: " + " | ".join(
        f"band {band}: " + ", ".join(f"{l} {b[l]}" for l in ("N2", "N1", "S1", "S2")) for (band, *_), b in zip(UNIT_BANDS, d["belts"])))


def print_rates(d=None):
    d = d or design()
    rec, data = d["rec"], d["data"]
    load = d["load"]
    print("belt loads of the unit bands at the rates they make:")
    for item in LANES:
        print(f"  {item:22}{load.get(item, 0):8.0f}/min")
    near = inserter_rate(data, d["near"])
    gears, chips = d["rows"]
    gear_cap = gears * min(craft_rate(rec, data, GEAR, GEAR), 2 * near / 2)       # 2 inserters of iron
    chip_cap = chips * min(craft_rate(rec, data, CHIP, CHIP), near, 2 * near / 3)  # cable handed over
    steel, cable = d["inter"]
    print(f"mall-1's rows: {gears} gear assemblers ({gear_cap:.0f}/min), {chips} circuit pairs ({chip_cap:.0f}/min), "
          f"{d['pipes']} pipe assemblers; mall-2: {steel} electric furnaces "
          f"({steel * craft_rate(rec, data, STEEL, STEEL, FURNACE):.0f} steel/min), {cable} cable assemblers, "
          f"{d['drills']} stone drills")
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
        east = base(e["item"]) == "splitter" and e["x"] == MALL_X + 1        # an east tap's splitter on the lane
        if base(e["item"]) in BELTS and (MALL_X - 1 <= math.floor(e["x"]) <= MALL_X or east) and e["y"] > -140:
            return lane_tier if lane_tier != "transport-belt" else None
        return None
    return force


def save_plan(logistic=True, quiet=False, dry=False):
    d = design()
    p1, dep1, p2, dep2 = lay(d, logistic, draw=not quiet)
    if not quiet:
        print(p1.picture)
    for p in (p1, p2):
        if p is None:
            continue
        # The rates above are an assembler 2's; a better assembler only where the mall makes it
        # itself (an assembler 3 takes speed modules: advanced circuits, plastic).
        tiers = {r for r in d["enabled"] if not (r.startswith("assembling-machine-") and r > AM2 and r not in d["got"])}
        p.apply_tiers(tiers, force=forced(d["lane_tier"]))
        p.tiers = False
        mark_replace(p, p.entities)
        print(f"{p.name}: {len(p.entities)} entities ({sum(1 for e in p.entities if e.get('replace'))} replace "
              f"what stands): {p.bill()}")
    p1.problems += hands([p for p in (p1, p2) if p])
    bare = [(item, chest) for item, chest, _ in dep1 + dep2 if not covered(*chest, d["ports"])]
    if logistic and bare:
        p1.problems.append("chests outside every roboport's logistic area: " + ", ".join(f"{i} {c}" for i, c in bare))
    if p1.problems:
        print("problems:\n  " + "\n  ".join(p1.problems))
        return 1
    print(f"mall-1 rows: {d['rows'][0]} gear assemblers, {d['pipes']} pipe assemblers, {d['rows'][1]} circuit pairs; "
          f"mall-2: {d['inter'][0]} electric furnaces, {d['inter'][1]} cable assemblers, {d['drills']} stone drills")
    for k, (band, *_) in enumerate(UNIT_BANDS):
        units = [f"{side[0]}{x} " + "<".join(u) for kk, side, x, u in d["placed"] if kk == k]
        print(f"band {band} ({', '.join(d['belts'][k][l] for l in ('N2', 'N1', 'S1', 'S2'))}): " + ", ".join(units))
    if d["left"]:
        print("left out: " + ", ".join(f"{i} ({why})" for i, _, why in d["left"]))
    if dry:
        return 0
    print(p1.save())
    if p2:
        print(p2.save(belts=d["belts"], placed=[[k, side, x, list(u)] for k, side, x, u in d["placed"]],
                      inter=list(d["inter"]), rows=list(d["rows"]), pipes=d["pipes"], drills=d["drills"]))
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
        sys.exit(save_plan("--depot" not in flags, "-q" in flags, "--dry" in flags))
    elif cmd == "feed":
        sys.exit(save_feed("-q" in flags, "--dry" in flags))
    elif cmd == "depots":
        _, dep1, _, dep2 = lay(design())
        for line in depot_lines(dep1 + dep2):
            print(line)
    else:
        print(__doc__)
        sys.exit(2)
