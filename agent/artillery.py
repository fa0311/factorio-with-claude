"""Artillery: the shell cell, the home battery beside it and remote positions (docs/artillery.md).

Artillery turrets out-range every worm (224 tiles against a behemoth worm's 48): the only weapon
that clears a nest nobody can walk to. A shell is 8 explosives + 4 explosive cannon shells + 1 radar.

  bin/artillery numbers                     the arithmetic: recipes, rates, shells and minutes per nest, evolution
  bin/artillery cell [--save] [--shells N]  plans/artillery-cell.json: explosives > cannon shells > artillery shells
                                            at the oil block (coal, sulfur, plastic belts and the water pipe stand
                                            there); steel and radars from stocked chests; a belt to the magazine chest
  bin/artillery home [--save] [--turrets N] plans/artillery-home.json: 1-2 turrets beside the magazine chest
  bin/artillery concrete [--save]           plans/artillery-concrete.json: the concrete the turrets are made of
  bin/artillery sites [X Y]                 where turrets reach which nest (default: the nest north of the base)
  bin/artillery plan X Y [--save] [--name N] [--turrets N] [--lasers N] [--shells N]
                                            plans/artillery-NAME.json: a remote position round requester chests
  bin/artillery depots                      the config/depots.json lines of the cell's chests (printed, not written)

Reads world.db and plans/; no RCON. Writes only plans/artillery-*.json, and only with --save.
"""
import math
import sys

from . import fort as F

# --- game numbers (Factorio 2.1.25, read from the game's prototypes 2026-12-21; wiki タレット agrees) ----
RANGE = 224                 # automatic range of an artillery turret (manual 560), no range research yet
MIN_RANGE = 32
COOLDOWN = 200 / 60.0       # seconds between two shells of one turret
TURRET_HP = 2000
TURRET_HOLDS = 5            # shells an inserter loads (automated_ammo_count); a shell stacks to 1 everywhere else
SHELL = {"physical": 1000, "explosion": 1000, "radius": 4}
TARGET = {                  # hp, {damage type: (flat, percent)}
    "biter-spawner": (350, {"physical": (2, 0.15), "explosion": (5, 0.0)}),
    "spitter-spawner": (350, {"physical": (2, 0.15), "explosion": (5, 0.0)}),
    "small-worm-turret": (200, {}),
    "medium-worm-turret": (500, {"physical": (5, 0.0), "explosion": (5, 0.15)}),
    "big-worm-turret": (1500, {"physical": (10, 0.0), "explosion": (10, 0.30)}),
    "behemoth-worm-turret": (3000, {"physical": (10, 0.0), "explosion": (10, 0.30)}),
}
RECIPES = {                 # name: (seconds, makes, ingredients); fluids too
    "artillery-shell": (15.0, 1, {"explosives": 8, "explosive-cannon-shell": 4, "radar": 1}),
    "explosive-cannon-shell": (8.0, 1, {"steel-plate": 2, "plastic-bar": 2, "explosives": 2}),
    "explosives": (4.0, 2, {"coal": 1, "sulfur": 1, "water": 10}),
    "radar": (0.5, 1, {"iron-plate": 10, "iron-gear-wheel": 5, "electronic-circuit": 5}),
    "artillery-turret": (40.0, 1, {"steel-plate": 60, "iron-gear-wheel": 40, "advanced-circuit": 20, "concrete": 60}),
    "concrete": (10.0, 10, {"stone-brick": 5, "iron-ore": 1, "water": 100}),
    "iron-gear-wheel": (0.5, 1, {"iron-plate": 2}),
}
SPEED = {"assembling-machine-1": 0.5, "assembling-machine-2": 0.75, "assembling-machine-3": 1.25, "chemical-plant": 1.0}
EVOLUTION_PER_SPAWNER = 0.002      # map setting destroy_factor, times (1 - evolution)^2
MISS = 1.25                        # shells fired per building: splash kills neighbours, some shells land on rubble

# --- design ------------------------------------------------------------------------------------
AM = "assembling-machine-3"        # what cell() lays when it is researched (layout.best_tier); the arithmetic's default
POLE = "medium-electric-pole"
NEST_SAFE = F.NEST_SAFE            # 70 tiles from any spawner or worm (robots.ENEMY_REACH 50 + depth)
RANGE_MARGIN = 4                   # tiles kept inside the range: world.db positions are rounded
CELL_NAME, HOME_NAME, CONCRETE_NAME = "artillery-cell", "artillery-home", "artillery-concrete"
NEST = (-45, -300)                 # the nest north of the base this was built for (13 spawners, 2026-12-21)
STOCK_SHELLS = 60                  # shells' worth of steel and radars the builders put into the cell's chests
MAGAZINE = "passive-provider-chest"   # 48 shells; a builders' depot now, robots' source once logistic robots fly
STOCKED = "requester-chest"        # a plain chest until logistic robots fly; then its request refills it

# The cell's ground (tiles; y grows south): the free block x 48..56, y -129..-120 at the oil block.
#   (54,-130) coal, heading east        oil2-coal: the plastic plants' coal lane
#   (57,-127) sulfur, heading south     v2-feed-sulfur-1
#   (54,-119) plastic, heading west     oil2-plastic's product lane
#   (60,-128), (62,-128) water pipes    oil-advanced
# What must stand there for the cell to work: checked by cell() against the map.
CELL_NEEDS = [((54, -130), "belt", "coal"), ((57, -127), "belt", "sulfur"), ((54, -119), "belt", "plastic-bar"),
              ((60, -128), "pipe", "water"), ((62, -128), "pipe", "water")]
BELT_NAMES = ("transport-belt", "fast-transport-belt", "express-transport-belt")
MAGAZINE_TILE = (49, -139)          # between the two home turrets, at the end of the shell belt
MAGAZINE_STAND = (48, -139)
CONCRETE_TILE = (65, -122)
CONCRETE_STAND = (65, -123)
HOME_TURRETS = [((48, -137), (49, -138), "south"), ((48, -143), (49, -140), "north")]   # top-left tile, inserter, drop
HOME_CENTRE = (49, -139)
SHELL_BELT = [(51, -128, "east"), (52, -128, "north"), (52, -129, "north", "input"), (52, -133, "north", "output"),
              (52, -134, "north"), (52, -135, "north"), (52, -136, "north"), (52, -137, "north"), (52, -138, "north"),
              (52, -139, "west"), (51, -139, "west")]


# --- arithmetic --------------------------------------------------------------------------------

def shell_damage(target):
    """Damage one direct hit does to `target` (physical + explosion, after its resistances)."""
    _, res = TARGET[target]
    total = 0.0
    for kind in ("physical", "explosion"):
        flat, pct = res.get(kind, (0, 0.0))
        total += max(SHELL[kind] - flat, 1) * (1 - pct)
    return total


def shells_for(target):
    return math.ceil(TARGET[target][0] / shell_damage(target))


def raw_per_shell():
    """What one shell takes from the belts and chests: {item: n} (radars are stocked whole)."""
    out = {}

    def walk(item, n):
        if item in ("artillery-shell", "explosive-cannon-shell", "explosives"):
            _, makes, ing = RECIPES[item]
            for sub, k in ing.items():
                walk(sub, n * k / makes)
        else:
            out[item] = out.get(item, 0) + n
    walk("artillery-shell", 1)
    return out


def cell_rate(chem=1, ecs=1, shell=1, machine=AM):
    """Shells a minute of the cell and the stage that limits it: (rate, {stage: shells/min})."""
    per = {"explosives": 16, "explosive-cannon-shell": 4, "artillery-shell": 1}
    made = {
        "explosives": chem * RECIPES["explosives"][1] * 60 / RECIPES["explosives"][0] * SPEED["chemical-plant"],
        "explosive-cannon-shell": ecs * 60 / RECIPES["explosive-cannon-shell"][0] * SPEED[machine],
        "artillery-shell": shell * 60 / RECIPES["artillery-shell"][0] * SPEED[machine],
    }
    stages = {k: made[k] / per[k] for k in per}
    return min(stages.values()), stages


def campaign(targets, turrets=2, rate=None, stock=0):
    """Shells and minutes to clear `targets` ({name: count}): the shells at MISS a building, the
    time the longer of making them (`rate` a minute after `stock` in the magazine) and firing them."""
    rate = cell_rate()[0] if rate is None else rate
    shells = math.ceil(sum(n * shells_for(name) for name, n in targets.items()) * MISS)
    fire = shells * COOLDOWN / turrets / 60
    make = max(shells - stock, 0) / rate
    return {"shells": shells, "minutes": max(fire, make), "fire_minutes": fire, "make_minutes": make}


def evolution_added(spawners, evolution):
    return spawners * EVOLUTION_PER_SPAWNER * (1 - evolution) ** 2


def raw_bill(items):
    """`items` broken down to plates, circuits, bricks (fort.RECIPES and the artillery recipes)."""
    recipes = dict(F.RECIPES)
    recipes.update({k: v[2] for k, v in RECIPES.items() if k in ("artillery-turret", "radar", "iron-gear-wheel")})
    recipes.update({"requester-chest": {"steel-chest": 1, "electronic-circuit": 3, "advanced-circuit": 1},
                    "passive-provider-chest": {"steel-chest": 1, "electronic-circuit": 3, "advanced-circuit": 1}})
    return F.raw(items, recipes)


# --- the map -----------------------------------------------------------------------------------

def enemy_buildings(at, reach=320):
    """[(name, x, y)] of spawners and worms within `reach` of `at` (world.db, one bounded query)."""
    from . import defense3 as D3
    try:
        return [(n, x, y) for n, x, y in D3._db().execute(
            "select name, x, y from entity where x between ? and ? and y between ? and ?",
            (at[0] - reach, at[0] + reach, at[1] - reach, at[1] + reach)) if n in TARGET]
    except Exception:
        return []


def roboports(at, reach=320):
    from . import defense3 as D3
    try:
        return [(x, y) for x, y in D3._db().execute(
            "select x, y from entity where name = 'roboport' and force = 'player' and x between ? and ? and y between ? and ?",
            (at[0] - reach, at[0] + reach, at[1] - reach, at[1] + reach))]
    except Exception:
        return []


def nests(buildings, link=40):
    """Enemy buildings grouped: [{centre, buildings: [(name, x, y)], spawners, worms}], the biggest first."""
    from . import defense3 as D3
    out = []
    for g in D3.groups([(x, y) for _, x, y in buildings], link=link):
        bs = [buildings[i] for i in g]
        out.append({"centre": (sum(b[1] for b in bs) / len(bs), sum(b[2] for b in bs) / len(bs)), "buildings": bs,
                    "spawners": sum(1 for b in bs if b[0].endswith("spawner")),
                    "worms": sum(1 for b in bs if b[0].endswith("worm-turret"))})
    return sorted(out, key=lambda n: -len(n["buildings"]))


def judge(at, buildings, ports=(), reach=RANGE - RANGE_MARGIN, safe=NEST_SAFE):
    """What turrets at `at` do: {in_range, too_near (inside the minimum range), nearest, safe,
    spawners_in_range, roboport (distance of the nearest, Chebyshev) and covered (inside its construction area)}."""
    ds = [(math.dist(at, (x, y)), n) for n, x, y in buildings]
    near = min((d for d, _ in ds), default=None)
    port = min((max(abs(p[0] - at[0]), abs(p[1] - at[1])) for p in ports), default=None)
    return {"in_range": sum(1 for d, _ in ds if MIN_RANGE <= d <= reach),
            "spawners_in_range": sum(1 for d, n in ds if MIN_RANGE <= d <= reach and n.endswith("spawner")),
            "too_near": sum(1 for d, _ in ds if d < MIN_RANGE), "nearest": near,
            "safe": near is None or near >= safe, "roboport": port,
            "covered": port is not None and port <= F.ROBOPORT["construction"]}


def nest_targets(nest):
    out = {}
    for n, _, _ in nest["buildings"]:
        out[n] = out.get(n, 0) + 1
    return out


def propose(nest, buildings, ports, most=3, step=8, safe=NEST_SAFE):
    """Remote positions for `nest`: spots inside a roboport's construction area, `safe` from every
    enemy building, with the whole nest in range; the ones that reach the most enemy buildings first. [{at, judge...}]"""
    out = []
    cx, cy = nest["centre"]
    seen = set()
    for px, py in ports:
        if math.dist((px, py), (cx, cy)) > RANGE + 60:
            continue
        for dx in range(-48, 49, step):
            for dy in range(-48, 49, step):
                at = (round(px + dx), round(py + dy))
                if at in seen:
                    continue
                seen.add(at)
                j = judge(at, nest["buildings"], ports)
                if j["in_range"] < len(nest["buildings"]) or not j["covered"]:
                    continue
                every = judge(at, buildings, ports)
                if not every["safe"] or every["nearest"] is None:
                    continue
                out.append({"at": at, **every, "nest_in_range": j["in_range"]})
    # the most enemy buildings in range first (what the home battery does not reach), then the safest
    out.sort(key=lambda s: (-s["in_range"], -round(s["nearest"] / 10), s["roboport"], s["at"]))
    picked = []
    for s in out:
        if all(math.dist(s["at"], q["at"]) >= 60 for q in picked):
            picked.append(s)
        if len(picked) >= most:
            break
    return picked


# --- the cell ----------------------------------------------------------------------------------

def _nearest_pole(world, at, reach=12):
    there = [t for t, n in world.solid.items() if n in F.POLES and math.dist(t, at) <= reach]
    return min(there, key=lambda t: (math.dist(t, at), t), default=None)


def _missing(p, needs, dx=0, dy=0):
    out = []
    for (x, y), kind, what in needs:
        name = p.world.solid.get((x + dx, y + dy), "")
        ok = name in BELT_NAMES if kind == "belt" else name == "pipe"
        if not ok:
            out.append(f"no {kind} of {what} at {x + dx},{y + dy} (found {name or 'nothing'}): the cell is laid out for the oil block as it stood on 2026-12-21")
    return out


def cell(shells=STOCK_SHELLS, world=None, reserve=None, dx=0, dy=0, name=CELL_NAME):
    """An agent.layout.Plan: the shell cell. One chemical plant (explosives), one assembler
    (explosive cannon shells), one assembler (artillery shells, placed last: its recipe comes with
    the artillery research), a magazine chest. Coal, sulfur and plastic by inserters off the
    standing lanes, water by pipe, steel and radars from chests the builders stock for `shells` shells."""
    from .layout import Plan, best_tier
    per = raw_per_shell()
    p = Plan(name, "", world=world, reserve=reserve)
    p.tiers = False
    am = best_tier("assembling-machine-1", p.world)                # the best researched tier (the tier rule)
    rate, stages = cell_rate(machine=am)
    limit = min(stages, key=stages.get)
    p.problems += _missing(p, CELL_NEEDS, dx, dy)
    if p.problems:
        return p
    a = lambda item, x, y, **kw: p.add(item, x + dx, y + dy, **kw)
    # power first
    p.phase = 0
    for t in ((55, -129), (52, -125), (56, -121), (51, -138)):
        a(POLE, *t)
    grid = _nearest_pole(p.world, (55 + dx, -129 + dy))
    if grid is None:
        p.problems.append(f"no standing pole within 12 tiles of {55 + dx},{-129 + dy}")
        return p
    p.wire((55 + dx, -129 + dy), grid, reach=7, item=POLE)
    # explosives: the plant faces south, so its first fluid input (the one a one-fluid recipe uses) is the tile
    # under its south-east corner (55,-125). Water: off the pipe at (60,-128), under the sulfur lane at y -125,
    # west along the free row y -124.
    p.phase = 1
    a("pipe", 60, -127, fluid="water")
    a("pipe-to-ground", 60, -126, dir="north", fluid="water")
    a("pipe-to-ground", 60, -124, dir="south", fluid="water")
    for t in ((60, -123), (59, -123), (59, -124), (58, -124), (57, -124), (56, -124), (56, -125), (55, -125)):
        a("pipe", *t, fluid="water")
    a("chemical-plant", 53, -128, dir="south", recipe="explosives")
    a("inserter", 54, -129, drop="south")                         # coal off (54,-130)
    a("inserter", 56, -127, drop="west")                          # sulfur off (57,-127)
    # explosive cannon shells, south of the plant
    a("inserter", 54, -125, drop="south")                         # explosives: plant > assembler
    a(am, 53, -124, recipe="explosive-cannon-shell")
    a("long-handed-inserter", 54, -121, drop="north")             # plastic off (54,-119), over the belt tile between
    a(STOCKED, 57, -123, put={"steel-plate": math.ceil(shells * per["steel-plate"])},
      request={"steel-plate": 400}, role="stock")
    a("inserter", 56, -123, drop="west")                          # steel: chest > assembler
    # the shell assembler's ring: everything but the machine itself
    a("inserter", 52, -126, drop="west")                          # explosives: plant > shell assembler
    a("inserter", 52, -124, drop="west")                          # cannon shells > shell assembler
    a(STOCKED, 50, -122, put={"radar": shells}, request={"radar": 50}, role="stock")
    a("inserter", 50, -123, drop="north")                         # radars: chest > shell assembler
    # shells: north out of the assembler onto a belt, under the three lanes at y -130..-132, to the magazine
    a("inserter", 51, -127, drop="north")
    for x, y, d, *ug in SHELL_BELT:
        a("underground-belt" if ug else "transport-belt", x, y, dir=d, **({"ug": ug[0]} if ug else {}))
    a("inserter", 50, -139, drop="west")                          # belt end > magazine
    a(MAGAZINE, *MAGAZINE_TILE, role="magazine", stand=[MAGAZINE_STAND[0] + dx + 0.5, MAGAZINE_STAND[1] + dy + 0.5])
    p.held.add((MAGAZINE_STAND[0] + dx, MAGAZINE_STAND[1] + dy))
    for (tx, ty), ins, _ in HOME_TURRETS:                         # the home battery's ground stays free
        p.held.update((tx + dx + i, ty + dy + j) for i in range(3) for j in range(3))
        p.held.add((ins[0] + dx, ins[1] + dy))
    # last: the recipe is not researched before `artillery`; the builder stops here and comes back
    p.phase = 2
    a(am, 49, -126, recipe="artillery-shell")
    p.description = (
        f"Artillery shell cell at the oil block: explosives (chemical plant; coal off the lane at y {-130 + dy}, sulfur "
        f"off the lane at x {57 + dx}, water by pipe), explosive cannon shells (plastic off the lane at y {-119 + dy}, "
        f"steel from a stocked chest), artillery shells (radars from a stocked chest) by belt to the magazine chest at "
        f"{MAGAZINE_TILE[0] + dx},{MAGAZINE_TILE[1] + dy}. {rate:.1f} shells/min with {am} (limited by {limit}); "
        f"the chests hold steel and radars for {shells} shells. The shell assembler is placed last (research: artillery). "
        "agent/artillery.py cell(), docs/artillery.md")
    return p


def home(turrets=2, world=None, reserve=None, name=HOME_NAME, enemies=None):
    """An agent.layout.Plan: 1-2 artillery turrets north and south of the cell's magazine chest,
    each loaded by an inserter from it."""
    from .layout import Plan
    if not 1 <= turrets <= len(HOME_TURRETS):
        raise ValueError(f"the home battery holds 1 to {len(HOME_TURRETS)} turrets; more stand at remote positions (plan X Y)")
    p = Plan(name, "", world=world, reserve=reserve)
    p.tiers = False
    mx, my = MAGAZINE_TILE
    cell_plan = p.reserved.get((mx, my))
    if not (cell_plan and cell_plan[1] == MAGAZINE) and p.world.solid.get((mx, my)) != MAGAZINE:
        p.problems.append(f"no magazine chest at {mx},{my}: bin/artillery cell --save first")
        return p
    for k, ((tx, ty), ins, drop) in enumerate(HOME_TURRETS[:turrets]):
        p.phase = 0
        p.add("inserter", *ins, drop=drop)
        p.phase = 1
        p.add("artillery-turret", tx, ty)
    j = judge(HOME_CENTRE, enemy_buildings(HOME_CENTRE) if enemies is None else enemies)
    p.description = (
        f"Home artillery battery: {turrets} artillery turret(s) at 48..50, y -143..-135, loaded by inserters from the "
        f"cell's magazine chest ({mx},{my}); {j['in_range']} enemy buildings in automatic range ({RANGE}), the nearest "
        f"{j['nearest'] and round(j['nearest'])} tiles off. No electricity but the inserters'. "
        "agent/artillery.py home(), docs/artillery.md")
    return p


def concrete(world=None, reserve=None, name=CONCRETE_NAME, crafts=20):
    """An agent.layout.Plan: one assembler making concrete (not hand-craftable: it takes water)
    from a stocked chest of bricks and iron ore into a builders' depot chest; `crafts` x 10 concrete."""
    from .layout import Plan, best_tier
    p = Plan(name, "", world=world, reserve=reserve)
    p.tiers = False
    am = best_tier("assembling-machine-1", p.world)
    if am == "assembling-machine-1":
        am = "assembling-machine-2"                                # the first tier takes no fluid
    p.problems += _missing(p, [((62, -128), "pipe", "water")])
    if p.problems:
        return p
    p.phase = 0
    p.add(POLE, 60, -121)
    p.add(POLE, 64, -121)
    if _nearest_pole(p.world, (64, -121), reach=7) is None and (56, -121) not in p.reserved:
        p.problems.append("no pole within 7 tiles of 64,-121")
        return p
    p.phase = 1
    p.add("pipe", 62, -127, fluid="water")
    p.add("pipe-to-ground", 62, -126, dir="north", fluid="water")     # under the sulfur lane at y -125
    p.add("pipe-to-ground", 62, -124, dir="south", fluid="water")
    p.add(am, 61, -123, recipe="concrete")                             # fluid input: top middle (62,-124)
    p.add("iron-chest", 59, -122, put={"stone-brick": 5 * crafts, "iron-ore": crafts}, role="stock")
    p.add("inserter", 60, -122, drop="east")
    p.add("inserter", 64, -122, drop="east")
    p.add("iron-chest", *CONCRETE_TILE, role="depot", stand=[CONCRETE_STAND[0] + 0.5, CONCRETE_STAND[1] + 0.5])
    p.held.add(CONCRETE_STAND)
    p.description = (
        f"Concrete for artillery turrets (60 each; concrete takes water, so no builder crafts it): one assembler at "
        f"61..63,-123..-121, water from the oil block's pipe at 62,-128, {5 * crafts} bricks and {crafts} iron ore in a "
        f"stocked chest, {10 * crafts} concrete into the depot chest at {CONCRETE_TILE[0]},{CONCRETE_TILE[1]}. "
        "agent/artillery.py concrete(), docs/artillery.md")
    return p


def depots(only=None, standing=True):
    """The config/depots.json entries of the chests builders take from: the plans that exist
    (`standing`), or the one plan `only`."""
    from .layout import PLANS
    out = []
    for plan, item, chest, stand in ((CONCRETE_NAME, "concrete", CONCRETE_TILE, CONCRETE_STAND),
                                     (CELL_NAME, "artillery-shell", MAGAZINE_TILE, MAGAZINE_STAND)):
        if (only is None or plan == only) and (not standing or (PLANS / f"{plan}.json").exists()):
            out.append({"item": item, "chest": [chest[0] + 0.5, chest[1] + 0.5],
                        "stand": [stand[0] + 0.5, stand[1] + 0.5], "plan": plan})
    return out


# --- a remote position -------------------------------------------------------------------------
# Local frame: the first magazine chest at (0, 0); a turret west and east of it, an inserter between
# each; the next pair 4 tiles south, its chest fed by a long-handed inserter from the chest above.
#   TTT i C i TTT      with lasers: a substation above the chest, laser turrets in a column
#   TTT   +   TTT      6 tiles west and east of the chest
#   TTT   l   TTT

def position_layout(x, y, turrets=2, lasers=0, shells=20):
    """Entities of a position, each {item, x, y (top-left tile), ...}: the chests are requester
    chests (artillery shells), the first stocked by the builders with `shells` shells."""
    if turrets < 1:
        raise ValueError("one turret at least")
    if lasers % 2 or lasers > 8:
        raise ValueError("laser turrets in pairs, eight at most")
    out = []
    pairs = (turrets + 1) // 2
    want = min(48, max(TURRET_HOLDS * 2, shells))
    if lasers:
        out.append({"item": "substation", "x": x - 1, "y": y - 3})
    else:
        out.append({"item": POLE, "x": x, "y": y - 1})
    for k in range(pairs):
        cy = y + 4 * k
        if k:
            out.append({"item": POLE, "x": x, "y": cy - 1})
            out.append({"item": "long-handed-inserter", "x": x, "y": cy - 2, "drop": "south"})
        chest = {"item": STOCKED, "x": x, "y": cy, "request": {"artillery-shell": want}, "role": "magazine"}
        if k == 0 and shells:
            chest["put"] = {"artillery-shell": shells}
        out.append(chest)
        out.append({"item": "inserter", "x": x - 1, "y": cy, "drop": "west"})
        out.append({"item": "artillery-turret", "x": x - 4, "y": cy - 1})
        if 2 * k + 1 < turrets:
            out.append({"item": "inserter", "x": x + 1, "y": cy, "drop": "east"})
            out.append({"item": "artillery-turret", "x": x + 2, "y": cy - 1})
    for k in range(lasers // 2):
        out.append({"item": "laser-turret", "x": x - 7, "y": y - 3 + 2 * k})
        out.append({"item": "laser-turret", "x": x + 6, "y": y - 3 + 2 * k})
    return out


def position_plan(name, x, y, turrets=2, lasers=0, shells=20, world=None, reserve=None, enemies=None, ports=None,
                  shift=8, safe=NEST_SAFE):
    """An agent.layout.Plan for a position at the spot nearest (x, y) (within `shift`) where it
    fits, wired to the nearest grid pole. `enemies` = [(name, x, y)] (default: world.db's).
    Returns (plan, info) or (None, reason)."""
    from . import defense3 as D3
    from .layout import Plan
    from .world import World
    world = world or World()
    enemies = enemy_buildings((x, y)) if enemies is None else enemies
    ports = roboports((x, y), 120) if ports is None else ports
    last, ground = "no spot", None
    spots = sorted(((dx, dy) for dx in range(-shift, shift + 1) for dy in range(-shift, shift + 1)),
                   key=lambda s: (math.hypot(*s), s))
    for dx, dy in spots:
        cx, cy = x + dx, y + dy
        j = judge((cx, cy), enemies, ports)
        if not j["safe"]:
            last = f"within {safe} tiles of an enemy building ({j['nearest']:.0f})"
            continue
        ents = position_layout(cx, cy, turrets, lasers, shells)
        if ground is None:
            p = Plan(name, "", world=world, reserve=reserve)
            ground = (p.reserved, p.reserved_dir, set(p.ignore))
        else:
            p = Plan(name, "", world=world, reserve=())
            p.reserved, p.reserved_dir, p.ignore = ground[0], ground[1], set(ground[2])
        p.tiers = False
        foot = [(e["x"] + i, e["y"] + j_) for e in ents for i in range(p.size(e["item"])[0]) for j_ in range(p.size(e["item"])[1])]
        if not all(p._can(*t) for t in foot):
            last = "blocked"
            continue
        p.phase = 0
        if not D3.place(p, [e for e in ents if e["item"] != "artillery-turret"], optional_walls=False) or p.problems:
            last = p.problems[0] if p.problems else "blocked"
            continue
        anchor = (cx - 1, cy - 4) if lasers else (cx, cy - 2)
        poles = F.grid_poles(world, p.reserved, set(foot), (cx, cy))
        if not poles:
            return None, f"no grid pole within {F.FEED_REACH} tiles of ({cx},{cy})"
        p.wire(anchor, poles[0], reach=9, item=POLE)
        if p.problems:
            last = p.problems[0]
            continue
        p.phase = 1
        D3.place(p, [e for e in ents if e["item"] == "artillery-turret"], optional_walls=False)
        if p.problems:
            last = p.problems[0]
            continue
        p.description = (
            f"Artillery position at ({cx},{cy}): {turrets} artillery turret(s) round requester chests of shells "
            f"(the first stocked with {shells} by the builders; refilled by logistic robots from the magazine chest "
            f"once they fly, by a builder's trip until then)"
            + (f", {lasers} laser turrets on a substation" if lasers else "")
            + f". {j['in_range']} enemy buildings in automatic range ({RANGE}), the nearest {j['nearest'] and round(j['nearest'])} "
              f"tiles off; nearest roboport {j['roboport']} tiles ({'inside' if j['covered'] else 'OUTSIDE'} its "
              "construction area). agent/artillery.py position_plan(), docs/artillery.md")
        meta = {"kind": "artillery", "at": [cx, cy], "turrets": turrets, "lasers": lasers, "shells": shells,
                "in_range": j["in_range"], "nearest_enemy": j["nearest"] and round(j["nearest"]),
                "roboport": j["roboport"], "covered": j["covered"], "grid_pole": list(poles[0])}
        return p, {"at": (cx, cy), "meta": meta, "judge": j}
    return None, last


# --- command line ------------------------------------------------------------------------------

def _fmt(d):
    return ", ".join(f"{k} {v:g}" if isinstance(v, float) else f"{k} {v}" for k, v in sorted(d.items(), key=lambda kv: -kv[1]))


def plan_bill(p):
    out = {}
    for e in p.entities:
        out[e["item"]] = out.get(e["item"], 0) + 1
        for item, n in (e.get("put") or {}).items():
            out[item] = out.get(item, 0) + n
    return out


def print_numbers(evolution=0.8425):
    rate, stages = cell_rate()
    print(f"artillery turret: range {MIN_RANGE}..{RANGE} automatic (560 by remote), one shell every {COOLDOWN:.2f} s, "
          f"{TURRET_HP} hp, no electricity; an inserter loads {TURRET_HOLDS} shells; a shell stacks to 1")
    print("shell: 1000 physical + 1000 explosion (radius 4): " + ", ".join(
        f"{n} {TARGET[n][0]} hp = {shells_for(n)} shell(s)" for n in TARGET))
    for name in ("artillery-shell", "explosive-cannon-shell", "explosives", "radar", "artillery-turret", "concrete"):
        s, makes, ing = RECIPES[name]
        print(f"  {name}: {s:g} s, {makes} from " + ", ".join(f"{k} {v}" for k, v in ing.items()))
    print("one shell from the belts and chests: " + _fmt(raw_per_shell()))
    print(f"cell (1 chemical plant, 2 {AM}): {rate:.2f} shells/min; stages " + ", ".join(
        f"{k} {v:.2f}" for k, v in stages.items()) + " shells/min")
    print("  a minute at that rate: " + _fmt({k: round(v * rate, 1) for k, v in raw_per_shell().items()}))
    bs = enemy_buildings(HOME_CENTRE, RANGE + 40)
    if not bs:
        print("no enemy buildings known round the home battery (no world.db?)")
        return
    for n in nests(bs):
        j = judge(HOME_CENTRE, n["buildings"])
        t = nest_targets(n)
        c = campaign(t)
        far = max(math.dist(HOME_CENTRE, (b[1], b[2])) for b in n["buildings"])
        print(f"nest ({n['centre'][0]:.0f},{n['centre'][1]:.0f}): {n['spawners']} spawners, {n['worms']} worms; "
              f"{j['in_range']}/{len(n['buildings'])} in range of the home battery (farthest {far:.0f}); "
              f"{c['shells']} shells = {c['make_minutes']:.0f} min of the cell, {c['fire_minutes']:.1f} min of two turrets' fire; "
              f"evolution +{evolution_added(n['spawners'], evolution):.5f}")


def print_sites(at=NEST):
    bs = enemy_buildings(at)
    ports = roboports(at)
    ns = [n for n in nests(bs) if math.dist(n["centre"], at) <= 60]
    if not ns:
        print(f"no nest known within 60 tiles of {at}")
        return []
    nest = ns[0]
    print(f"nest ({nest['centre'][0]:.0f},{nest['centre'][1]:.0f}): {nest['spawners']} spawners, {nest['worms']} worms")
    j = judge(HOME_CENTRE, nest["buildings"], ports)
    every = judge(HOME_CENTRE, bs, ports)
    print(f"0. home battery {HOME_CENTRE} (bin/artillery home): {j['in_range']}/{len(nest['buildings'])} of the nest in range, "
          f"{every['in_range']} enemy buildings in all; nearest enemy building {every['nearest']:.0f} tiles; fed by belt "
          f"from the cell, no robots and no trips")
    found = propose(nest, bs, ports)
    for k, s in enumerate(found, 1):
        print(f"{k}. ({s['at'][0]},{s['at'][1]}): the whole nest and {s['in_range']} enemy buildings in all in range; nearest "
              f"enemy building {s['nearest']:.0f} tiles; roboport {s['roboport']} tiles (inside its construction area); "
              f"shells by a builder's trip until logistic robots fly")
        print(f"     bin/artillery plan {s['at'][0]} {s['at'][1]} --name NAME")
    if not found:
        print("no remote spot inside a roboport's construction area reaches the whole nest from 70 tiles off")
    return found


def _opt(args, flag, default=None):
    if flag not in args:
        return default
    i = args.index(flag)
    val = args[i + 1]
    del args[i:i + 2]
    return val


def _show(p, save, **meta):
    if p.problems:
        sys.exit(f"{p.name}: cannot lay this out:\n  " + "\n  ".join(p.problems))
    b = plan_bill(p)
    print(f"{p.name}: {len(p.entities)} entities")
    print("  " + p.description)
    print("  items: " + _fmt(b))
    print("  raw:   " + _fmt(raw_bill(b)))
    if save:
        print(f"  saved {p.save(**meta)}")
    else:
        print(f"  not saved (--save writes plans/{p.name}.json)")
    return p


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        sys.exit(__doc__)
    cmd = args.pop(0)
    save = "--save" in args
    args = [a for a in args if a != "--save"]
    turrets = int(_opt(args, "--turrets", 2))
    lasers = int(_opt(args, "--lasers", 0))
    shells = _opt(args, "--shells")
    name = _opt(args, "--name")
    if cmd == "numbers":
        return print_numbers()
    if cmd == "cell":
        return _show(cell(int(shells or STOCK_SHELLS)), save, depots=depots(CELL_NAME, standing=False))
    if cmd == "home":
        return _show(home(turrets), save)
    if cmd == "concrete":
        return _show(concrete(), save, depots=depots(CONCRETE_NAME, standing=False))
    if cmd == "depots":
        import json
        for d in depots():
            print(" " + json.dumps(d, ensure_ascii=False) + ",")
        return
    if cmd == "sites":
        return print_sites((int(args[0]), int(args[1])) if len(args) >= 2 else NEST)
    if cmd == "plan":
        x, y = int(args[0]), int(args[1])
        name = "artillery-" + (name or f"{'m' if x < 0 else ''}{abs(x)}-{'m' if y < 0 else ''}{abs(y)}")
        if name in (CELL_NAME, HOME_NAME, CONCRETE_NAME):
            sys.exit(f"{name} is the generator's own plan: pick another --name")
        p, info = position_plan(name, x, y, turrets, lasers, int(shells or 20))
        if p is None:
            sys.exit(f"{name}: no position at ({x},{y}): {info}")
        return _show(p, save, defense=info["meta"])
    sys.exit(__doc__)


if __name__ == "__main__":
    main()
