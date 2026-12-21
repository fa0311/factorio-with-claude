"""Forts: defensive positions nobody walks to (docs/fort.md).

Laser turrets on the electric grid behind three wall layers, a roboport and a stocked storage
chest inside (robots mend and rebuild), substations, two pole lines to the grid; flamethrower
turrets only where oil is piped. No magazine, no hauler, no builder after the first build.

  bin/fort numbers [LASERS]                 the arithmetic: damage, kill times, power, item cost
  bin/fort layout X Y FACING [--lasers N] [--flamers N]     one fort's entities (text)
  bin/fort plan X Y FACING [--save] [--name NAME] [--lasers N] [--flamers N] [--fluid NAME]
                [--gate] [--near] [--shift N] [--covers PLAN,PLAN] [--retires PLAN,PLAN]
                                            plans/fort-NAME.json (without --save: checked, printed, not written)
  bin/fort sites [--box X1 Y1 X2 Y2] [--minutes N]
                                            3-6 fort sites for a front (default: the north-west), with the reasons

Reads world.db, plans/, runtime/threat-nests.json and the director's log; no RCON. Writes only
plans/fort-*.json, and only with --save. A fort plan is queued by the operator (config/plan-graph.json).
"""
import math
import sys

from . import defense3 as D3
from .paths import ROOT, RUNTIME

# --- game numbers (Factorio 2.1.25: prototypes and the force's bonuses, read from the game 2026-12-21;
#     the wiki page タレット gives the same base values) ---------------------------------------
LASER = {"damage": 20.0, "rate": 1.5, "range": 24, "hp": 1000, "shot_j": 800e3, "drain_w": 24e3}
LASER_DAMAGE_BONUS = 1.1      # laser-weapons-damage-4: +20 +20 +30 +40 %
LASER_SPEED_BONUS = 1.7       # laser-shooting-speed-6: +10 +20 +30 +30 +40 +40 %
FLAMER = {"range": 30, "min_range": 6, "arc_deg": 120, "hp": 1400, "fluid_per_s": 3.0,
          "fire_dps": (13, 78), "burning_dps": 90, "bonus": 0.6 * 2}   # refined-flammables-3: +60 % ammo and +60 % turret
ENEMY = {                      # hp, attack range, damage, cooldown (ticks), speed (tiles/tick), laser resistance
    "big-biter": (375, 1.5, 30, 35, 0.23, 0.0),
    "big-spitter": (200, 15, 36, 100, 0.15, 0.0),
    "behemoth-biter": (3000, 1.5, 90, 50, 0.30, 0.0),
    "behemoth-spitter": (1500, 16, 60, 100, 0.15, 0.0),
}
WORM_RANGE = {"small-worm-turret": 25, "medium-worm-turret": 30, "big-worm-turret": 38, "behemoth-worm-turret": 48}
WALL_HP = 350
ROBOPORT = {"logistic": 25, "construction": 55, "idle_w": 50e3, "charge_w": 4 * 500e3}
ACCUMULATOR = {"j": 5e6, "w": 300e3}
RECIPES = {                    # ingredients (the game's recipes, 2026-12-21)
    "laser-turret": {"steel-plate": 20, "battery": 12, "electronic-circuit": 20},
    "flamethrower-turret": {"steel-plate": 30, "iron-gear-wheel": 15, "engine-unit": 5, "pipe": 10},
    "roboport": {"steel-plate": 45, "iron-gear-wheel": 45, "advanced-circuit": 45},
    "substation": {"steel-plate": 10, "copper-cable": 6, "advanced-circuit": 5},
    "medium-electric-pole": {"steel-plate": 2, "iron-stick": 4, "copper-cable": 2},
    "storage-chest": {"steel-chest": 1, "electronic-circuit": 3, "advanced-circuit": 1},
    "buffer-chest": {"steel-chest": 1, "electronic-circuit": 3, "advanced-circuit": 1},
    "stone-wall": {"stone-brick": 5},
    "gate": {"stone-wall": 1, "steel-plate": 2, "electronic-circuit": 2},
    "repair-pack": {"iron-gear-wheel": 2, "electronic-circuit": 2},
    "steel-chest": {"steel-plate": 8},
    "pipe": {"iron-plate": 1},
    "pipe-to-ground": {"pipe": 5, "iron-plate": 2.5},
}

# --- design ----------------------------------------------------------------------------------
LASERS = 16                 # 60 big biters in 8.3 s, a mixed 40 + 20 group in 7.0 s (numbers())
RINGS = (3, 4, 5)           # three wall layers: 9.5 s of three big biters on one spot (wall_seconds())
STOCK = {"repair-pack": 100, "stone-wall": 100, "laser-turret": 2}     # the storage chest's first fill
REQUEST = {"repair-pack": 100, "stone-wall": 100, "laser-turret": 4}   # the buffer chest's standing request
NEST_SAFE = 70              # tiles from the fort's centre to the nearest spawner or worm at least:
                            # robots.ENEMY_REACH (50: no walker, no robot goes nearer) plus the fort's own depth to its front wall
LINK = 50                   # two roboports whose centres differ by at most this in x and in y are one network
FEED_SEP = 30               # tiles between the two grid poles the fort is wired to (two routes)
FEED_REACH = 160            # tiles: grid poles farther than this are not looked at
CLEARED = ("entity-ghost",)
FREE = ("character-corpse",)   # on the map as solid, in the game nothing stands on it: built over
POLE = "medium-electric-pole"
POLES = ("small-electric-pole", "medium-electric-pole", "big-electric-pole", "substation")
NW_BOX = (-560, -720, -180, -140)   # the north-west front (docs/fort.md)
DIRS, OPPOSITE = D3.DIRS, D3.OPPOSITE


# --- arithmetic ------------------------------------------------------------------------------

def laser_shot(target="big-biter"):
    return LASER["damage"] * (1 + LASER_DAMAGE_BONUS) * (1 - ENEMY[target][5])


def laser_rate():
    return LASER["rate"] * (1 + LASER_SPEED_BONUS)


def laser_dps(target="big-biter"):
    return laser_shot(target) * laser_rate()


def laser_watts():
    """One laser turret while it fires: shots a second x 800 kJ (the idle 24 kW besides)."""
    return laser_rate() * LASER["shot_j"]


def group_hp(group):
    return sum(n * ENEMY[name][0] for name, n in group.items())


def kill_seconds(group, lasers=LASERS, watts=None):
    """Seconds `lasers` turrets take to kill `group` ({enemy: count}), every turret in range and
    no shot wasted. `watts`: the power the grid can spare; less than the turrets ask slows them."""
    dps = lasers * laser_dps()
    if watts is not None:
        dps *= min(1.0, watts / (lasers * laser_watts()))
    return group_hp(group) / dps


def group_joules(group):
    """Energy the kill costs: whole shots per enemy x 800 kJ."""
    return sum(n * math.ceil(ENEMY[name][0] / laser_shot(name)) * LASER["shot_j"] for name, n in group.items())


def wall_seconds(layers=len(RINGS), biters=3, enemy="big-biter"):
    """Seconds `biters` of `enemy` on one wall piece take through `layers` layers (D3.hit: the wall's resistance)."""
    _, _, dmg, cd, _, _ = ENEMY[enemy]
    per = D3.hit(dmg, D3.WALL[1], D3.WALL[2]) * 60.0 / cd
    return layers * WALL_HP / (biters * per)


def lasers_for(group, seconds):
    return math.ceil(group_hp(group) / (laser_dps() * seconds))


def numbers(lasers=LASERS):
    big = {"big-biter": 60}
    mixed = {"big-biter": 40, "big-spitter": 20}
    return {
        "shot": laser_shot(), "rate": laser_rate(), "dps": laser_dps(), "mw_each": laser_watts() / 1e6,
        "mw_peak": lasers * laser_watts() / 1e6,
        "kw_idle": (lasers * LASER["drain_w"] + ROBOPORT["idle_w"]) / 1e3,
        "shots_big_biter": math.ceil(ENEMY["big-biter"][0] / laser_shot()),
        "shots_big_spitter": math.ceil(ENEMY["big-spitter"][0] / laser_shot()),
        "outrange_big_spitter": LASER["range"] - ENEMY["big-spitter"][1],
        "outrange_behemoth_spitter": LASER["range"] - ENEMY["behemoth-spitter"][1],
        "s_60_big": kill_seconds(big, lasers), "s_mixed": kill_seconds(mixed, lasers),
        "s_60_big_20mw": kill_seconds(big, lasers, 20e6),
        "mj_60_big": group_joules(big) / 1e6, "mj_mixed": group_joules(mixed) / 1e6,
        "wall_s": wall_seconds(), "lasers_60_big_in_wall_time": lasers_for(big, wall_seconds()),
        "approach_s": (LASER["range"] - max(RINGS) - 2) / (ENEMY["big-biter"][4] * 60),
        "accumulators_for_peak": math.ceil(lasers * laser_watts() / ACCUMULATOR["w"]),
    }


def bill(entities):
    out = {}
    for e in entities:
        out[e["item"]] = out.get(e["item"], 0) + 1
        for item, n in (e.get("put") or {}).items():
            out[item] = out.get(item, 0) + n
    return out


def raw(items, recipes=RECIPES):
    """`items` ({item: n}) broken down through RECIPES to what the bus, the chests and the chemical plants give."""
    out = {}

    def walk(item, n):
        if item in recipes:
            for sub, k in recipes[item].items():
                walk(sub, n * k)
        else:
            out[item] = out.get(item, 0) + n
    for item, n in items.items():
        walk(item, n)
    return {k: math.ceil(v) for k, v in out.items()}


# --- layout ----------------------------------------------------------------------------------
# Local frame (defense3._frame): u runs along the front, v points at the enemy.
#   v  4..5    front laser row            v -1..0   back laser row
#   v  1..3    substations (v 2..3); flamethrower turrets (v 1..3) and their pipe header (v 1)
#   v -5..-2   roboport, storage chest, buffer chest; a medium pole in each back corner (v -5)
# Wall rings RINGS tiles outside the block (u 0..L-1, v -5..5), a two-tile door (or gates) at the back.

BACK, FRONT_V = -5, 5


def substations(length):
    return sorted(set(list(range(3, length - 4, 8)) + [length - 5]))


def fort_layout(cx, cy, facing, lasers=LASERS, flamers=0, rings=RINGS, gate=False, fluid="crude-oil",
                stock=STOCK, request=REQUEST):
    """Entities of one fort, each {item, x, y (top-left tile), w, h, ...extra}; (cx, cy) is the
    middle of the laser block. Saved in phase order: inside first, walls last (a builder is never
    walled in or out while the inside is unfinished)."""
    if lasers % 2 or lasers < 8:
        raise ValueError("laser turrets come in pairs, eight at least")
    U, V = D3._frame(facing)
    length = lasers
    o = (cx - U[0] * (length // 2), cy - U[1] * (length // 2))
    out, taken = [], set()
    along = next(d for d, vec in DIRS.items() if vec == U)

    def put(item, u, v, w=1, h=1, **extra):
        cells = D3._cells(o, U, V, u, v, w, h)
        if taken & set(cells):
            raise ValueError(f"{item} overlaps at {u},{v}")
        taken.update(cells)
        x0, y0 = min(c[0] for c in cells), min(c[1] for c in cells)
        # w, h as the map has them (x, y): a 2 x 3 turret facing east or west lies 3 x 2
        out.append({"item": item, "x": x0, "y": y0, "w": max(c[0] for c in cells) - x0 + 1,
                    "h": max(c[1] for c in cells) - y0 + 1, **extra})

    # power first: nothing fires, charges or mends without it
    for u in substations(length):
        put("substation", u, 2, 2, 2)
    put(POLE, 0, BACK)
    put(POLE, length - 1, BACK)
    put("roboport", length // 2 - 2, BACK, 4, 4)
    put("storage-chest", length // 2 + 2, -2, put=dict(stock))
    put("buffer-chest", length // 2 + 3, -2, request=dict(request))
    for k in range(length // 2):
        put("laser-turret", 2 * k, 4, 2, 2)
        put("laser-turret", 2 * k, -1, 2, 2)
    if flamers:
        first = length // 2 - flamers
        for k in range(flamers):
            put("flamethrower-turret", first + 2 * k, 1, 2, 3, dir=facing, fluid=fluid)
        # the header: pipes along v = 1 from the first turret to the -u side, under the walls, a stub outside
        for u in range(-1, first):
            put("pipe", u, 1, fluid=fluid)
        put("pipe-to-ground", -2, 1, dir=along, fluid=fluid)
        put("pipe-to-ground", -max(rings) - 1, 1, dir=OPPOSITE[along], fluid=fluid)
        put("pipe", -max(rings) - 2, 1, fluid=fluid, role="fluid-stub")
    door = {length // 2 - 1, length // 2}
    side = "east" if facing in ("north", "south") else "north"   # unverified: which way a gate in this wall faces
    for m in rings:
        for u in range(-m, length + m):
            for v in range(BACK - m, FRONT_V + 1 + m):
                if u in (-m, length - 1 + m) or v in (BACK - m, FRONT_V + m):
                    if v == BACK - m and u in door:
                        if gate:
                            put("gate", u, v, dir=side)
                        continue
                    put("stone-wall", u, v)
    return out


def anchors(cx, cy, facing, lasers=LASERS, rings=RINGS):
    """The two tiles just outside the back wall, behind the corner poles: where the grid lines start."""
    U, V = D3._frame(facing)
    o = (cx - U[0] * (lasers // 2), cy - U[1] * (lasers // 2))
    v = BACK - max(rings) - 1
    return [D3._cells(o, U, V, u, v, 1, 1)[0] for u in (0, lasers - 1)]


def box(cx, cy, facing, lasers=LASERS, rings=RINGS):
    """(x1, y1, x2, y2), inclusive tiles, of the fort with its walls."""
    U, V = D3._frame(facing)
    o = (cx - U[0] * (lasers // 2), cy - U[1] * (lasers // 2))
    m = max(rings)
    cells = D3._cells(o, U, V, -m, BACK - m - 1, lasers + 2 * m, FRONT_V - BACK + 2 * m + 2)
    return (min(c[0] for c in cells), min(c[1] for c in cells), max(c[0] for c in cells), max(c[1] for c in cells))


def grid_poles(world, reserved, mine, near, reach=FEED_REACH):
    """Pole tiles that stand or are planned by another plan, within `reach` of `near`, nearest first."""
    there = {t for t, n in world.solid.items() if n in POLES and t not in mine and math.dist(t, near) <= reach}
    there |= {t for t, (_, item) in reserved.items() if item in POLES and t not in mine and math.dist(t, near) <= reach}
    return sorted(there, key=lambda t: (math.dist(t, near), t))


def feeds(poles, a1, a2, sep=FEED_SEP):
    """[(anchor, grid pole)]: the nearest grid pole and the nearest one at least `sep` tiles from
    it (another line, most likely another route), each given to the anchor nearer to it."""
    if not poles:
        return []
    first = min(poles, key=lambda t: min(math.dist(t, a1), math.dist(t, a2)))
    rest = [t for t in poles if math.dist(t, first) >= sep]
    pair = [first] + ([min(rest, key=lambda t: min(math.dist(t, a1), math.dist(t, a2)))] if rest else [])
    if len(pair) == 1:
        return [(min((a1, a2), key=lambda a: math.dist(a, first)), first)]
    straight = math.dist(a1, pair[0]) + math.dist(a2, pair[1])
    crossed = math.dist(a1, pair[1]) + math.dist(a2, pair[0])
    return [(a1, pair[0]), (a2, pair[1])] if straight <= crossed else [(a1, pair[1]), (a2, pair[0])]


def pole_graph(poles):
    """{tile: [tiles]}: standing pole tiles joined where a wire reaches (the smaller reach of the
    two; the game wires poles that close when they are placed). `poles` = {tile: name}."""
    from .layout import WIRE_REACH
    pts = sorted(poles)
    cell = {}
    for t in pts:
        cell.setdefault((t[0] // 32, t[1] // 32), []).append(t)
    g = {t: [] for t in pts}
    for t in pts:
        for i in (-1, 0, 1):
            for j in (-1, 0, 1):
                for o in cell.get((t[0] // 32 + i, t[1] // 32 + j), ()):
                    if o != t and math.dist(o, t) <= min(WIRE_REACH[poles[o]], WIRE_REACH[poles[t]]) + 1.0:
                        g[t].append(o)
    return g


def _reach(g, start, gone=()):
    """{tile: previous tile} of everything reachable from the `start` tiles without the `gone` ones."""
    prev = {t: None for t in start if t not in gone}
    todo = list(prev)
    while todo:
        nxt = []
        for t in todo:
            for o in g[t]:
                if o not in prev and o not in gone:
                    prev[o] = t
                    nxt.append(o)
        todo = nxt
    return prev


def independent_feeds(poles, generators, a1, a2, sep=FEED_SEP, near=12, reach=FEED_REACH):
    """[(anchor, grid pole)] with two routes that share no pole: the first is the pole nearest
    the anchors that is wired through to a generator; the second the nearest one still wired to
    a generator when every pole on the first one's way there is gone (and `sep` from the first).
    Poles farther than `reach` from both anchors are not offered. One pair when the grid in reach
    is a single line; [] when no pole in reach hangs on a generator."""
    g = pole_graph(poles)
    src = [t for t in g if any(math.dist(t, gen) <= near for gen in generators)]
    live = _reach(g, src)
    d = lambda t: min(math.dist(t, a1), math.dist(t, a2))
    if not any(d(t) <= reach for t in live):
        return []
    first = min(live, key=lambda t: (d(t), t))
    way, at = set(), first
    while at is not None and at not in src:
        way.add(at)
        at = live[at]
    # a 2 x 2 pole is four tiles of one pole: its other tiles go with it
    way |= {o for t in list(way) for o in g[t] if poles[o] == poles[t] and math.dist(o, t) < 1.5}
    left = _reach(g, src, gone=way)
    rest = [t for t in left if math.dist(t, first) >= sep and d(t) <= reach]
    pair = [first] + ([min(rest, key=lambda t: (d(t), t))] if rest else [])
    if len(pair) == 1:
        return [(min((a1, a2), key=lambda a: math.dist(a, first)), first)]
    straight = math.dist(a1, pair[0]) + math.dist(a2, pair[1])
    crossed = math.dist(a1, pair[1]) + math.dist(a2, pair[0])
    return [(a1, pair[0]), (a2, pair[1])] if straight <= crossed else [(a1, pair[1]), (a2, pair[0])]


def enemies_near(at, reach=120):
    """Spawner and worm positions within `reach` of `at` (world.db); [] without a map."""
    try:
        return [(x, y) for name, x, y in D3._db().execute(
            "select name, x, y from entity where x between ? and ? and y between ? and ?",
            (at[0] - reach, at[0] + reach, at[1] - reach, at[1] + reach))
            if name.endswith("spawner") or name in WORM_RANGE]
    except Exception:
        return []


def generators_near(at, reach=400):
    """Generator positions within `reach` of `at` (world.db, table generator); [] without a map."""
    try:
        return [(x, y) for x, y in D3._db().execute(
            "select x, y from generator where x between ? and ? and y between ? and ?",
            (at[0] - reach, at[0] + reach, at[1] - reach, at[1] + reach))]
    except Exception:
        return []


WALKABLE = ("transport-belt", "underground-belt", "splitter", "gate", "rail", "straight-rail", "curved-rail-a", "curved-rail-b", "half-diagonal-rail")
DOOR_MARGIN = 8     # tiles beyond the walls a builder must get through to count as outside


def door_open(ents, solid, reserved, water, clear=(), retires=()):
    """Can a walker get from outside to the fort's inside once it stands? A flood from DOOR_MARGIN
    tiles outside the walls over every tile that holds nothing standing or planned (belts and gates
    are walked over; what the fort clears, and the plans it retires, do not count) must reach a tile
    beside the roboport. fort-nw-north (2026-12-21) had its door on the wall of the bastion it
    replaces: 11 pieces inside were never placed (walk: no path)."""
    foot = {(e["x"] + i, e["y"] + j) for e in ents if e["item"] != "gate" for i in range(e["w"]) for j in range(e["h"])}
    xs, ys = [t[0] for t in foot], [t[1] for t in foot]
    x1, x2, y1, y2 = min(xs) - DOOR_MARGIN, max(xs) + DOOR_MARGIN, min(ys) - DOOR_MARGIN, max(ys) + DOOR_MARGIN

    def shut(t):
        if t in foot or t in water:
            return True
        if t in solid and t not in clear and not any(w in solid[t] for w in WALKABLE):
            return True
        r = reserved.get(t)
        return bool(r) and r[0] not in retires and not any(w in r[1] for w in WALKABLE)
    port = next((e for e in ents if e["item"] == "roboport"), None) or next(e for e in ents if e["item"] != "stone-wall")
    goal = {(port["x"] + i, port["y"] + j) for i in range(-1, port["w"] + 1) for j in range(-1, port["h"] + 1)} - foot
    edge = [(x, y) for x in range(x1, x2 + 1) for y in (y1, y2)] + [(x, y) for y in range(y1, y2 + 1) for x in (x1, x2)]
    seen = {t for t in edge if not shut(t)}
    todo = list(seen)
    while todo:
        x, y = todo.pop()
        if (x, y) in goal:
            return True
        for t in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
            if t not in seen and x1 <= t[0] <= x2 and y1 <= t[1] <= y2 and not shut(t):
                seen.add(t)
                todo.append(t)
    return False


def fort_plan(name, x, y, facing, lasers=LASERS, flamers=0, rings=RINGS, gate=False, fluid="crude-oil",
              shift=16, world=None, reserve=None, cleared=CLEARED, covers=(), retires=(), nests=(),
              generators=None, enemies=None, safe=NEST_SAFE):
    """An agent.layout.Plan for a fort facing `facing`, at the first centre within `shift` tiles
    of (x, y) where everything but walls fits (walls give way to what stands), wired to the grid
    by two medium-pole lines. With `generators` (default: world.db's, [] = unknown) the two lines
    end on poles whose ways to a generator share no pole (independent_feeds); without, on the
    nearest pole and the nearest one FEED_SEP from it (feeds). No spot nearer than `safe` to one of
    `enemies` (spawner and worm positions; default: world.db's around the site) is taken.
    Returns (plan, info) or (None, reason); info = {at, feeds, bill, meta}."""
    from .layout import Plan
    from .world import World
    world = world or World()
    last, ground = "no spot", None
    n = numbers(lasers)
    if enemies is None:
        enemies = enemies_near((x, y))
    free = {t for t, name in world.solid.items() if name in FREE and abs(t[0] - x) <= 80 and abs(t[1] - y) <= 80}
    spots = [(dx, dy) for r in range(0, shift + 1, 2) for dx in range(-r, r + 1, 2) for dy in range(-r, r + 1, 2)
             if max(abs(dx), abs(dy)) == r]
    # first a spot where every wall piece fits (a belt through the wall is a hole); then any
    for whole in (True, False):
        for dx, dy in spots:
            if True:
                cx, cy = x + dx, y + dy
                if any(math.dist(e, (cx, cy)) < safe for e in enemies):
                    last = f"within {safe} tiles of an enemy building"
                    continue
                ents = fort_layout(cx, cy, facing, lasers, flamers, rings, gate, fluid)
                desc = (f"Fort facing {facing} at ({cx},{cy}): {lasers} laser turrets"
                        + (f", {flamers} flamethrower turrets on {fluid}" if flamers else "")
                        + f", {len(rings)} wall layers, a roboport with a stocked storage chest and a buffer chest, "
                          f"substations, two pole lines to the grid (docs/fort.md). Peak {n['mw_peak']:.0f} MW, "
                          f"idle {n['kw_idle']:.0f} kW. Nests {list(nests)}.")
                if ground is None:
                    p = Plan(name, desc, world=world, reserve=reserve)
                    p.ignore |= free
                    ground = (p.reserved, p.reserved_dir, set(p.ignore))
                else:
                    p = Plan(name, desc, world=world, reserve=())
                    p.reserved, p.reserved_dir, p.ignore = ground[0], ground[1], set(ground[2])
                hard = [(e["x"] + i, e["y"] + j) for e in ents if whole or e["item"] != "stone-wall"
                        for i in range(e["w"]) for j in range(e["h"])]
                if any((t in ground[0] or t in world.water or (t in world.solid and world.solid[t] not in cleared
                                                                and t not in world.wild)) and t not in ground[2]
                       for t in hard):
                    last = "blocked"
                    continue
                foot = {(e["x"] + i, e["y"] + j) for e in ents for i in range(e["w"]) for j in range(e["h"])}
                p.clear = sorted(t for t in foot if world.solid.get(t) in cleared)
                p.ignore.update(p.clear)
                if not door_open(ents, world.solid, ground[0], world.water, set(p.clear), retires):
                    last = "the door opens onto something standing or planned: nobody gets in"
                    continue
                inside = [e for e in ents if e["item"] not in ("stone-wall", "gate")]
                shell = [e for e in ents if e["item"] in ("stone-wall", "gate")]
                p.phase = 0
                if not D3.place(p, inside) or p.problems:
                    last = p.problems[0] if p.problems else "blocked"
                    continue
                a1, a2 = anchors(cx, cy, facing, lasers, rings)
                mine = set(foot)
                # the walls' tiles are held while the pole lines are routed: no pole where a wall goes
                held = {(e["x"], e["y"]) for e in shell}
                p.held |= held
                gens = generators_near((cx, cy)) if generators is None else generators
                lines = []
                if gens:
                    standing = {t: n for t, n in world.solid.items() if n in POLES and t not in mine
                                and math.dist(t, (cx, cy)) <= 400}
                    lines = independent_feeds(standing, gens, a1, a2)
                independent = len(lines) == 2
                if not lines:
                    lines = feeds(grid_poles(world, p.reserved, mine, (cx, cy)), a1, a2)
                if not lines:
                    return None, f"no grid pole within {FEED_REACH} tiles of ({cx},{cy})"
                p.phase = 1
                for a, pole in lines:
                    p.wire(a, pole, reach=9, item=POLE)
                p.held -= held
                if p.problems:
                    last = p.problems[0]
                    continue
                p.phase = 2
                D3.place(p, shell)
                if p.problems:
                    last = p.problems[0]
                    continue
                walls = sum(1 for e in p.entities if e["item"] == "stone-wall")
                meta = {"kind": "fort", "facing": facing, "at": [cx, cy], "lasers": lasers, "flamers": flamers,
                        "mw_peak": round(n["mw_peak"], 1), "kw_idle": round(n["kw_idle"]),
                        "covers": list(covers), "retires": list(retires), "nests": [list(t) for t in nests],
                        "feeds": [list(pole) for _, pole in lines], "feeds_independent": independent,
                        "walls_left_out": len([e for e in shell if e["item"] == "stone-wall"]) - walls}
                return p, {"at": (cx, cy), "feeds": lines, "bill": bill(D3.plan_json(p)["entities"]), "meta": meta}
    return None, last


# --- sites -----------------------------------------------------------------------------------

def in_box(p, b):
    return b[0] <= p[0] <= b[2] and b[1] <= p[1] <= b[3]


def clusters(losses, link=40):
    """Loss lines grouped (single linkage): [{centre, lines, lost, plans, by}] with the most lines first."""
    pts = [(h["x"], h["y"]) for h in losses]
    out = []
    for g in D3.groups(pts, link=link):
        hs = [losses[i] for i in g]
        plans, by = {}, {}
        for h in hs:
            for n in h["plans"]:
                n = n.split(";")[0].strip()
                plans[n] = plans.get(n, 0) + 1
            for b in h.get("by", []):
                by[b] = by.get(b, 0) + 1
        out.append({"centre": (sum(h["x"] for h in hs) / len(hs), sum(h["y"] for h in hs) / len(hs)),
                    "lines": len(hs), "lost": sum(h["lost"] for h in hs), "plans": plans, "by": by})
    return sorted(out, key=lambda c: -c["lines"])


def nests_of(enemies, link=40):
    """Enemy buildings grouped into nests: [(x, y, buildings)]."""
    return [(sum(enemies[i][0] for i in g) / len(g), sum(enemies[i][1] for i in g) / len(g), len(g))
            for g in D3.groups(list(enemies), link=link)]


def source_of(centre, enemies, set_offs=(), reach=320, near=80):
    """Where a site's attacks come from: the nest (group of enemy buildings) within `reach` with
    the most weight for its distance; weight = 3 a building + the sizes of the attack groups seen
    setting off within `near` tiles of it, over distance squared. (x, y) or None."""
    best, at = 0.0, None
    for x, y, n in nests_of(enemies):
        d = math.dist((x, y), centre)
        if d > reach:
            continue
        w = 3 * n + sum(k for ox, oy, k in set_offs if math.dist((ox, oy), (x, y)) <= near)
        score = w / max(d, 20.0) ** 2
        if score > best:
            best, at = score, (x, y)
    return at


def stand_off(centre, source, enemies, safe=NEST_SAFE, step=4, limit=80):
    """The site moved straight away from the nearest enemy building until none is within `safe`
    (a fort is no assault: lasers reach 24, a big worm 38). Returns (x, y) or None."""
    x, y = centre
    for _ in range(limit // step + 1):
        near = [e for e in enemies if math.dist(e, (x, y)) < safe]
        if not near:
            return (round(x), round(y))
        e = min(near, key=lambda e: math.dist(e, (x, y)))
        d = math.dist(e, (x, y)) or 1.0
        x, y = x + (x - e[0]) / d * step, y + (y - e[1]) / d * step
    return None


def settle(site, facing, enemies, water, safe=NEST_SAFE, reach=40, step=4, wet=0.02, lasers=LASERS):
    """The spot nearest `site` (within `reach`) whose box is dry and that keeps `safe` from every
    enemy building; `site` itself when none is found."""
    wet_set = set(water)
    best = None
    for dx in range(-reach, reach + 1, step):
        for dy in range(-reach, reach + 1, step):
            x, y = site[0] + dx, site[1] + dy
            if any(math.dist(e, (x, y)) < safe for e in enemies):
                continue
            b = box(x, y, facing, lasers)
            n = sum(1 for xx in range(b[0], b[2] + 1) for yy in range(b[1], b[3] + 1) if (xx, yy) in wet_set)
            if n > wet * (b[2] - b[0] + 1) * (b[3] - b[1] + 1):
                continue
            d = math.hypot(dx, dy)
            if best is None or d < best[0]:
                best = (d, (x, y))
    return best[1] if best else site


def judge(site, facing, roboports, poles, water, bastions, lasers=LASERS):
    """Reasons for and against a fort at `site`: {linked, roboport, pole, wet, replaces, score, why}."""
    x, y = site
    port = min(roboports, key=lambda r: max(abs(r[0] - x), abs(r[1] - y)), default=None)
    gap = max(abs(port[0] - x), abs(port[1] - y)) if port else None
    linked = gap is not None and gap <= LINK
    pole = min(poles, key=lambda t: math.dist(t, site), default=None)
    pole_d = math.dist(pole, site) if pole else None
    b = box(x, y, facing, lasers)
    area = (b[2] - b[0] + 1) * (b[3] - b[1] + 1)
    wet = sum(1 for t in water if in_box(t, b)) / area
    replaces = sorted(n for n, c in bastions.items() if math.dist(c, site) <= 45)
    why = []
    why.append(f"roboport {port[0]:.0f},{port[1]:.0f} is {gap:.0f} tiles off: " +
               ("one network with the fort's" if linked else f"{math.ceil((gap - LINK) / LINK)} more roboport(s) to link it")
               if port else "no roboport known near: extend the network first")
    why.append(f"grid pole {pole_d:.0f} tiles off" if pole else "no pole near")
    if wet > 0.02:
        why.append(f"{wet:.0%} of the box is water: the generator shifts it")
    if replaces:
        why.append("replaces " + ", ".join(replaces))
    score = (2 if linked else 0) + (1 if pole_d is not None and pole_d <= 40 else 0) - (2 if wet > 0.25 else 0)
    return {"linked": linked, "roboport": port, "pole": pole, "wet": wet, "replaces": replaces, "score": score, "why": why}


def propose(losses, set_offs, enemies, roboports, poles, water, bastions, box_=NW_BOX, most=6, least=3):
    """Fort sites for a front: the loss clusters in the box, then the bastions standing there with
    no losses logged, each moved NEST_SAFE off the enemy and facing where its attacks start."""
    out = []
    seeds = [(c["centre"], c) for c in clusters([h for h in losses if in_box((h["x"], h["y"]), box_)])]
    seeds += [(c, {"lines": 0, "lost": 0, "plans": {n: 0}, "by": {}}) for n, c in sorted(bastions.items())
              if in_box(c, box_)]
    for centre, c in seeds:
        if len(out) >= most or (c["lines"] == 0 and len(out) >= least):
            break
        src = source_of(centre, enemies, set_offs)
        if src is None:
            continue
        site = stand_off(centre, src, enemies)
        if site is None or any(math.dist(site, o["site"]) < 70 for o in out):
            continue
        facing = D3.cardinal(src[0] - site[0], src[1] - site[1])
        site = settle(site, facing, enemies, water)
        if any(math.dist(site, o["site"]) < 70 for o in out):
            continue
        j = judge(site, facing, roboports, poles, water, bastions)
        nest = min(enemies, key=lambda e: math.dist(e, site), default=None)
        out.append({"site": site, "facing": facing, "source": (round(src[0]), round(src[1])),
                    "nest_distance": round(math.dist(nest, site)) if nest else None,
                    "lines": c["lines"], "lost": c["lost"], "plans": c["plans"], "by": c["by"], **j})
    return sorted(out, key=lambda s: (-s["lines"], -s["score"]))


def load(box_=NW_BOX, minutes=D3.LOSS_WINDOW, margin=120):
    """What propose() needs, from world.db (the box and a margin: bounded), plans/ and the director's log."""
    import glob
    import json
    import os
    db = D3._db()
    b = (box_[0] - margin, box_[1] - margin, box_[2] + margin, box_[3] + margin)
    q = "select name, x, y from entity where x between ? and ? and y between ? and ?"
    enemies, ports, poles = [], [], []
    for name, x, y in db.execute(q, (b[0], b[2], b[1], b[3])):
        if name.endswith("spawner") or name in WORM_RANGE:
            enemies.append((x, y))
        elif name == "roboport":
            ports.append((x, y))
        elif name in POLES:
            poles.append((x, y))
    water = [(x, y) for x, y in db.execute("select x, y from water where x between ? and ? and y between ? and ?",
                                           (box_[0], box_[2], box_[1], box_[3]))]
    bastions = {}
    for f in glob.glob(str(ROOT / "plans" / "bastion-*.json")):
        try:
            p = json.load(open(f, encoding="utf-8"))
        except (OSError, ValueError):
            continue
        ts = [(e["x"], e["y"]) for e in p.get("entities", []) if e.get("item") == "gun-turret"]
        if ts:
            bastions[os.path.basename(f)[:-5]] = (sum(t[0] for t in ts) / len(ts), sum(t[1] for t in ts) / len(ts))
    losses, offs, _ = D3.read_hits(D3.log_tail(), minutes)
    return {"losses": losses, "set_offs": offs, "enemies": enemies, "roboports": ports, "poles": poles,
            "water": water, "bastions": bastions}


# --- command line ----------------------------------------------------------------------------

def print_numbers(lasers=LASERS):
    n = numbers(lasers)
    print(f"laser turret (damage-4, speed-6): {n['shot']:.0f} a shot x {n['rate']:.2f}/s = {n['dps']:.0f} dps, "
          f"{n['mw_each']:.2f} MW while it fires, 24 kW idle; range 24")
    print(f"  big biter 375 hp: {n['shots_big_biter']} shots; big spitter 200 hp: {n['shots_big_spitter']} shots; no laser "
          f"resistance; spitters reach 15 (behemoth 16): the lasers start {n['outrange_big_spitter']} tiles earlier")
    print(f"{lasers} lasers: 60 big biters in {n['s_60_big']:.1f} s ({n['mj_60_big']:.0f} MJ), 40 big biters + 20 big "
          f"spitters in {n['s_mixed']:.1f} s ({n['mj_mixed']:.0f} MJ); with only 20 MW to spare {n['s_60_big_20mw']:.0f} s")
    print(f"  peak {n['mw_peak']:.0f} MW, idle {n['kw_idle']:.0f} kW; {n['accumulators_for_peak']} accumulators "
          f"(300 kW each) would carry the peak alone")
    print(f"walls: {len(RINGS)} layers hold three big biters {n['wall_s']:.1f} s on one spot; biters cross the "
          f"laser range to the wall in {n['approach_s']:.1f} s; {n['lasers_60_big_in_wall_time']} lasers kill 60 big biters in that time")
    b = bill(fort_layout(0, 0, "north", lasers))
    print("items: " + ", ".join(f"{k} {v}" for k, v in sorted(b.items(), key=lambda kv: -kv[1])))
    print("raw:   " + ", ".join(f"{k} {v}" for k, v in sorted(raw(b).items(), key=lambda kv: -kv[1])))


def print_layout(cx, cy, facing, lasers=LASERS, flamers=0):
    glyph = {"laser-turret": "L", "flamethrower-turret": "F", "stone-wall": "#", "roboport": "R", "substation": "S",
             POLE: "+", "storage-chest": "s", "buffer-chest": "b", "pipe": "=", "pipe-to-ground": "u", "gate": "g"}
    ents = fort_layout(cx, cy, facing, lasers, flamers)
    marks = {(e["x"] + i, e["y"] + j): glyph[e["item"]] for e in ents for i in range(e["w"]) for j in range(e["h"])}
    xs, ys = [t[0] for t in marks], [t[1] for t in marks]
    for yy in range(min(ys), max(ys) + 1):
        print("".join(marks.get((xx, yy), ".") for xx in range(min(xs), max(xs) + 1)))
    print(", ".join(f"{k} {v}" for k, v in sorted(bill(ents).items())))


def print_sites(box_=NW_BOX, minutes=D3.LOSS_WINDOW):
    data = load(box_, minutes)
    found = propose(box_=box_, **data)
    print(f"fort sites in {box_} from {len(data['losses'])} loss lines of the last {minutes} min, "
          f"{len(data['enemies'])} enemy buildings, {len(data['roboports'])} roboports:")
    for k, s in enumerate(found, 1):
        print(f"{k}. ({s['site'][0]},{s['site'][1]}) facing {s['facing']}: {s['lines']} loss lines ({s['lost']} entities) on "
              f"{', '.join(sorted(s['plans'])) or '-'}; attacks start around {s['source']}; nearest enemy building "
              f"{s['nest_distance']} tiles")
        for w in s["why"]:
            print(f"     {w}")
        print(f"     bin/fort plan {s['site'][0]} {s['site'][1]} {s['facing']} --name NAME"
              + (f" --retires {','.join(s['replaces'])}" if s["replaces"] else ""))
    return found


def _opt(args, flag, default=None, n=1):
    if flag not in args:
        return default
    i = args.index(flag)
    vals = args[i + 1:i + 1 + n]
    del args[i:i + 1 + n]
    return vals[0] if n == 1 else vals


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        sys.exit(__doc__)
    cmd = args.pop(0)
    lasers = int(_opt(args, "--lasers", LASERS))
    flamers = int(_opt(args, "--flamers", 0))
    if cmd == "numbers":
        return print_numbers(int(args[0]) if args else lasers)
    if cmd == "layout":
        return print_layout(int(args[0]), int(args[1]), args[2], lasers, flamers)
    if cmd == "sites":
        b = _opt(args, "--box", None, 4)
        return print_sites(tuple(int(v) for v in b) if b else NW_BOX, int(_opt(args, "--minutes", D3.LOSS_WINDOW)))
    if cmd == "plan":
        save = "--save" in args
        gate = "--gate" in args
        near = "--near" in args    # wire to the nearest grid poles (two lines FEED_SEP apart), not to far ones with separate ways to a generator
        args = [a for a in args if a not in ("--save", "--gate", "--near")]
        name = _opt(args, "--name")
        fluid = _opt(args, "--fluid", "crude-oil")
        shift = int(_opt(args, "--shift", 16))
        covers = [n for n in (_opt(args, "--covers", "") or "").split(",") if n]
        retires = [n for n in (_opt(args, "--retires", "") or "").split(",") if n]
        x, y, facing = int(args[0]), int(args[1]), args[2]
        if facing not in DIRS:
            sys.exit(f"FACING is one of {', '.join(DIRS)}")
        name = "fort-" + (name or f"{'m' if x < 0 else ''}{abs(x)}-{'m' if y < 0 else ''}{abs(y)}")
        p, info = fort_plan(name, x, y, facing, lasers, flamers, gate=gate, fluid=fluid, shift=shift,
                            covers=covers, retires=retires, generators=[] if near else None)
        if p is None:
            sys.exit(f"{name}: no fort at ({x},{y}) facing {facing}: {info}")
        b = info["bill"]
        print(f"{name}: fort at {info['at']} facing {facing}, {len(p.entities)} entities; grid poles "
              f"{[pole for _, pole in info['feeds']]}"
              + ("  (two routes sharing no pole)" if info["meta"]["feeds_independent"] else
                 "  NOT PROVEN INDEPENDENT (no generator known on this grid, or one line only)"))
        print("  items: " + ", ".join(f"{k} {v}" for k, v in sorted(b.items(), key=lambda kv: -kv[1])))
        print("  raw:   " + ", ".join(f"{k} {v}" for k, v in sorted(raw(b).items(), key=lambda kv: -kv[1])))
        if info["meta"]["walls_left_out"]:
            print(f"  {info['meta']['walls_left_out']} wall pieces left out (something stands there)")
        if getattr(p, "clear", None):
            print(f"  {len(p.clear)} tiles hold ghosts: deconstruct them first")
        if save:
            print(f"  saved {p.save(defense=info['meta'])}")
        else:
            print("  not saved (--save writes plans/%s.json)" % name)
        return p
    sys.exit(__doc__)


if __name__ == "__main__":
    main()
