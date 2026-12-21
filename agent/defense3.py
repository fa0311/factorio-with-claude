"""Defence v3: few walled strongpoints (bastions) facing the nests the cloud reaches, fed by
robots or a belt, inside a roboport network wider than the pollution cloud (docs/defense-v3.md).

  python3 -m agent.defense3 audit       turret groups, ghosts, who owns them, keep or retire (world.db, no RCON)
  python3 -m agent.defense3 sites       bastion positions and facings from runtime/threat-nests.json + world.db
  python3 -m agent.defense3 research    damage per second per turret against each biter, research step by step
  python3 -m agent.defense3 layout X Y FACING [TURRETS]   one bastion's entities (text)
  bin/defense3 guard [--save] [--minutes 120] [--min 6]
                                        bastions for plans bitten again and again (director.log sentinel
                                        lines); --save writes plans/bastion-hit-N.json (the director runs it)

Prototype: reads only (world.db, plans/, runtime/threat-nests.json); writes nothing. The
generator entry points the operator wires in are `bastion_layout`/`place` (a plan), `fronts`
(where), `retire_list` (what goes) and `ammo_request_lua` (robots carry magazines to turrets).
"""
import glob
import json
import math
import os
import re
import sqlite3
import sys
import time

from .paths import ROOT, RUNTIME

# --- game numbers (Factorio 2.1.25 prototypes, read 2026-12-20) ------------------------------
GUN_RANGE = 18
GUN_RATE = 10.0          # shots per second (cooldown 6 ticks) before the shooting-speed bonus
LASER_RANGE = 24
LASER_DAMAGE = 20        # per shot, cooldown 40 ticks; 800 kJ a shot
LASER_RATE = 1.5
ROUNDS = 10              # rounds per magazine
AMMO_DAMAGE = {"firearm-magazine": 5, "piercing-rounds-magazine": 8}
ENEMY = {                # hp, flat physical, percent physical, bite damage, bite cooldown (ticks), speed (tiles/tick)
    "medium-biter": (75, 4, 0.10, 15, 35, 0.24),
    "big-biter": (375, 8, 0.10, 30, 35, 0.23),
    "behemoth-biter": (3000, 12, 0.10, 90, 50, 0.30),
}
WALL = (350, 3, 0.20)    # stone wall: hp, flat and percent physical resistance
TURRET_HP = 400
# Research effects (prototypes): bullet damage and gun-turret attack bonus per level, shooting speed per level.
DAMAGE_STEP = {1: 0.1, 2: 0.1, 3: 0.2, 4: 0.2, 5: 0.2, 6: 0.4}
SPEED_STEP = {1: 0.1, 2: 0.2, 3: 0.2, 4: 0.3}
RESEARCH = [             # (technology, units, seconds per unit, packs)
    ("physical-projectile-damage-3", 300, 60, "red green military"),
    ("weapon-shooting-speed-3", 300, 60, "red green military"),
    ("physical-projectile-damage-4", 400, 60, "red green military"),
    ("weapon-shooting-speed-4", 400, 60, "red green military"),
    ("laser", 100, 30, "red green blue"),
    ("laser-turret", 150, 30, "red green military blue"),
    ("physical-projectile-damage-5", 500, 60, "red green military blue"),
]

# --- design ----------------------------------------------------------------------------------
LINK = 18                # tiles: turrets this close belong to one group (the gun's range)
HOT_GAP = 2              # chunks: a nest the cloud is this close to will be fed pollution soon
NEAR = 160               # tiles: ...or a nest this close to a polluter of ours
FRONT = 45               # tiles of a site's nest-facing front one bastion holds (12-turret block + 2 x range - overlap)
SITE_R = 60              # tiles: polluters this close to the one nearest the nest make up its front
STANDOFF = 14            # tiles from the outermost polluter to the bastion's centre, toward the nest
WORM_SAFE = 55           # tiles: no bastion this close to a nest centre (big worms reach 38 from their own spot)
KEEP_R = 26              # a standing turret this close to a bastion's centre is part of it (kept)
TURRETS = 12             # per bastion: kills 30 big biters in 5 s at damage-4 + speed-4 (research())
RINGS = (3, 4)           # wall rings this many tiles outside the turret block (two layers)
SPACING = 46             # roboport lattice (agent/robots.py SPACING)
ANCHOR = (108, -194)     # agent/robots.py CLOUD_ANCHOR
KEEP_PLANS = ("defense-1-ne", "defense-3-west", "defense-4-south", "defense-5-piercing", "ammo-depot",
              "ammo-piercing")   # the magazine and piercing lines: ammunition sources, not scattered posts
TURRET_PLAN_PREFIXES = ("defense-", "coal-nw-guard", "east-iron-guard")

POLLUTERS = ("electric-mining-drill", "burner-mining-drill", "stone-furnace", "steel-furnace", "electric-furnace",
             "boiler", "assembling-machine-1", "assembling-machine-2", "assembling-machine-3", "oil-refinery",
             "chemical-plant", "pumpjack", "rocket-silo")

DIRS = {"north": (0, -1), "east": (1, 0), "south": (0, 1), "west": (-1, 0)}
OPPOSITE = {"north": "south", "south": "north", "east": "west", "west": "east"}


# --- arithmetic ------------------------------------------------------------------------------

def hit(damage, flat, percent):
    """Damage one hit does after resistance (the game's rule: below the flat value a hit does 1 / (2 + flat - damage))."""
    d = damage - flat if damage > flat else 1.0 / (2.0 + flat - damage)
    return d * (1.0 - percent)


def bonuses(damage_level, speed_level):
    """(bullet damage bonus, gun-turret attack bonus, shooting speed bonus) after those research levels."""
    dmg = sum(DAMAGE_STEP[i] for i in range(1, damage_level + 1))
    spd = sum(SPEED_STEP[i] for i in range(1, speed_level + 1))
    return dmg, dmg, spd


def turret_dps(enemy, ammo="piercing-rounds-magazine", damage_level=2, speed_level=2):
    """Damage per second one gun turret does to `enemy` (ENEMY key)."""
    hp, flat, pct = ENEMY[enemy][:3]
    b, t, s = bonuses(damage_level, speed_level)
    per = hit(AMMO_DAMAGE[ammo] * (1 + b) * (1 + t), flat, pct)
    return per * GUN_RATE * (1 + s)


def magazines_per_kill(enemy, ammo="piercing-rounds-magazine", damage_level=2):
    hp, flat, pct = ENEMY[enemy][:3]
    b, t, _ = bonuses(damage_level, 0)
    return hp / hit(AMMO_DAMAGE[ammo] * (1 + b) * (1 + t), flat, pct) / ROUNDS


def bite_dps(enemy, on_wall=False):
    _, _, _, dmg, cd, _ = ENEMY[enemy]
    per = hit(dmg, WALL[1], WALL[2]) if on_wall else dmg
    return per * 60.0 / cd


def seconds_to_kill(n, enemy, turrets, damage_level=2, speed_level=2):
    return n * ENEMY[enemy][0] / (turrets * turret_dps(enemy, damage_level=damage_level, speed_level=speed_level))


def research():
    """Rows: (step, dps on a big biter, magazines a big biter, 12 turrets vs 30 big biters seconds)."""
    rows = []
    for name, d, s in (("now (damage-2, speed-2)", 2, 2), ("+ damage-3", 3, 2), ("+ speed-3", 3, 3),
                       ("+ damage-4", 4, 3), ("+ speed-4", 4, 4)):
        rows.append((name, turret_dps("big-biter", damage_level=d, speed_level=s),
                     magazines_per_kill("big-biter", damage_level=d),
                     seconds_to_kill(30, "big-biter", TURRETS, d, s)))
    return rows


# --- groups ----------------------------------------------------------------------------------

def groups(points, link=LINK):
    """Single-linkage groups of points (lists of indices), largest first."""
    par = list(range(len(points)))

    def find(i):
        while par[i] != i:
            par[i] = par[par[i]]
            i = par[i]
        return i
    cells = {}
    for i, (x, y) in enumerate(points):
        cells.setdefault((math.floor(x / link), math.floor(y / link)), []).append(i)
    for (cx, cy), ids in cells.items():
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j in cells.get((cx + dx, cy + dy), ()):
                    for i in ids:
                        if i < j and math.dist(points[i], points[j]) <= link:
                            par[find(i)] = find(j)
    out = {}
    for i in range(len(points)):
        out.setdefault(find(i), []).append(i)
    return sorted(out.values(), key=len, reverse=True)


# --- where the bastions go -------------------------------------------------------------------

def cardinal(dx, dy):
    if abs(dx) >= abs(dy):
        return "east" if dx > 0 else "west"
    return "south" if dy > 0 else "north"


def hot(nest, polluters):
    """A nest that is or will soon be fed pollution, or stands near our polluters."""
    if nest.get("cloud_gap", 99) <= HOT_GAP:
        return True
    return any(math.dist((nest["x"], nest["y"]), p) <= NEAR for p in polluters)


def _settle(b, ground, reach=16):
    """Move a bastion to the nearest spot within `reach` where ground(x, y, facing) holds (None: no spot)."""
    if ground is None or ground(b["x"], b["y"], b["facing"]):
        return b
    for r in range(2, reach + 1, 2):
        for dx in range(-r, r + 1, 2):
            for dy in range(-r, r + 1, 2):
                if max(abs(dx), abs(dy)) == r and ground(b["x"] + dx, b["y"] + dy, b["facing"]):
                    return {**b, "x": b["x"] + dx, "y": b["y"] + dy}
    return None


def _line(lead, u, site, front=FRONT, standoff=STANDOFF, margin=0):
    """Bastion centres holding `site` (points) against what comes from direction `u` (unit):
    the points' spread across u (plus `margin` each side), ceil(width / front) of them, standing
    `standoff` out from `lead` (the site's point nearest the enemy) along u."""
    (px, py), (ux, uy) = lead, u
    vx, vy = -uy, ux                           # across the front
    across = [(p[0] - px) * vx + (p[1] - py) * vy for p in site] or [0.0]
    lo, hi = min(across) - margin, max(across) + margin
    k = max(1, math.ceil((hi - lo) / front))
    return [(px + vx * (lo + (hi - lo) * (i + 0.5) / k) + ux * standoff,
             py + vy * (lo + (hi - lo) * (i + 0.5) / k) + uy * standoff) for i in range(k)]


def fronts(nests, polluters, front=FRONT, standoff=STANDOFF, ground=None):
    """Bastions: [{x, y, facing, nests: [(x, y)], site: (x, y)}]. For each hot nest the polluter
    nearest it marks the site; the site's polluters near it that face the nest (their
    spread across the bearing) are the front (SITE_R), held by ceil(width / front) bastions standing
    `standoff` out from that front toward the nest. Bastions within 30 tiles of each other merge.
    `ground(x, y, facing)`: whether a bastion fits there; a bastion moves up to 16 tiles to fit,
    or is reported with "no_ground"."""
    out = []
    for n in nests:
        if not polluters or not hot(n, polluters):
            continue
        nx, ny = n["x"], n["y"]
        px, py = min(polluters, key=lambda p: math.dist(p, (nx, ny)))
        d = math.dist((px, py), (nx, ny))
        if d < 1:
            continue
        ux, uy = (nx - px) / d, (ny - py) / d      # toward the nest
        site = [p for p in polluters if math.dist(p, (px, py)) <= SITE_R]
        for bx, by in _line((px, py), (ux, uy), site, front, standoff):
            if math.dist((bx, by), (nx, ny)) < WORM_SAFE:
                continue   # the nest is on our doorstep: bin/assault, not a bastion
            b = {"x": round(bx), "y": round(by), "facing": cardinal(ux, uy),
                 "nests": [(round(nx), round(ny))], "site": (round(px), round(py))}
            out.append(_settle(b, ground) or {**b, "no_ground": True})
    merged = []
    for b in out:
        twin = next((m for m in merged if math.dist((m["x"], m["y"]), (b["x"], b["y"])) < 30), None)
        if twin:
            twin["nests"] = sorted(set(twin["nests"]) | set(b["nests"]))
        else:
            merged.append(b)
    return merged


# --- one bastion -----------------------------------------------------------------------------

def _frame(facing):
    """(U, V): U runs along the turret block, V points at the enemy."""
    vx, vy = DIRS[facing]
    return (-vy, vx) if facing in ("north", "south") else (vy, -vx), (vx, vy)


def _cells(o, U, V, u, v, w, h):
    """World tiles of a w (along U) x h (along V) footprint whose local corner is (u, v)."""
    return [(o[0] + (u + i) * U[0] + (v + j) * V[0], o[1] + (u + i) * U[1] + (v + j) * V[1])
            for i in range(w) for j in range(h)]


def bastion_layout(cx, cy, facing, turrets=TURRETS, belt=False, rings=RINGS, roboport=True):
    """Entities of one bastion, each {item, x, y (top-left tile), w, h, ...extra}.
    Turrets in two rows either side of a spine (belt + inserters when `belt`, else left free for
    one later), two closed stone-wall rings, a roboport and a medium pole behind. The belt, when
    laid, enters under the walls by underground belt from the U ends."""
    if turrets % 2:
        raise ValueError("turrets come in pairs")
    U, V = _frame(facing)
    per = turrets // 2
    length = 2 * per
    o = (cx - U[0] * (length // 2), cy - U[1] * (length // 2))   # local (0, 0): the spine's first tile
    out, taken = [], set()

    def put(item, u, v, w=1, h=1, **extra):
        cells = _cells(o, U, V, u, v, w, h)
        if taken & set(cells):
            raise AssertionError(f"{item} overlaps at {u},{v}")
        taken.update(cells)
        out.append({"item": item, "x": min(c[0] for c in cells), "y": min(c[1] for c in cells), "w": w, "h": h, **extra})

    for k in range(per):
        put("gun-turret", 2 * k, 2, 2, 2, put={"piercing-rounds-magazine": 20})
        put("gun-turret", 2 * k, -3, 2, 2, put={"piercing-rounds-magazine": 20})
    spine = [(u, 0) for u in range(length)]
    along = next(d for d, vec in DIRS.items() if vec == U)
    if belt:
        for u, v in spine:
            put("transport-belt", u, v, dir=along)
        for k in range(per):
            put("inserter", 2 * k, 1, drop=facing)
            put("inserter", 2 * k, -1, drop=OPPOSITE[facing])
        for u in range(3, length, 6):
            put("medium-electric-pole", u, 1)
    # walls: rings around the block (u 0..length-1, v -3..3), with a two-tile opening at the back
    # (away from the enemy) on the spine's line of sight: closed rings shut the builders out of the
    # inside ("walk: no path" at bastion-nw2, 2026-12-20), and a robot-less bastion is mended by hand
    door = {length // 2 - 1, length // 2}
    for m in rings:
        for u in range(-m, length + m):
            for v in range(-3 - m, 4 + m):
                if u in (-m, length - 1 + m) or v in (-3 - m, 3 + m):
                    if v == -3 - m and u in door:
                        continue
                    put("stone-wall", u, v)
    if belt:   # the feed: underground pair under both rings at the spine's start
        m1, m2 = min(rings), max(rings)
        put("underground-belt", -m2 - 1, 0, dir=along, ug="input")
        put("underground-belt", -m1 + 1, 0, dir=along, ug="output")
        for u in range(-m1 + 2, 0):
            put("transport-belt", u, 0, dir=along)
    if roboport:   # behind the block, outside the walls, centred on it
        back = -3 - max(rings) - 2 - 4
        put("roboport", length // 2 - 2, back, 4, 4)
        put("medium-electric-pole", length // 2 + 2, back + 3)
    return out


def place(plan, entities, optional_walls=True):
    """Add a bastion's entities to an agent.layout.Plan (optional walls give way to what stands)."""
    ok = True
    for e in entities:
        extra = {k: v for k, v in e.items() if k not in ("item", "x", "y", "w", "h")}
        ok &= bool(plan.add(e["item"], e["x"], e["y"], optional=(optional_walls and e["item"] == "stone-wall"), **extra))
    return ok


POLES = ("small-electric-pole", "medium-electric-pole", "big-electric-pole")


CLEARED = ("entity-ghost", "gun-turret")   # what a bastion may stand on: the old posts it replaces go first


def bastion_plan(name, b, turrets=TURRETS, belt=False, shift=12, world=None, cleared=CLEARED, reserve=None):
    """An agent.layout.Plan for bastion `b` ({x, y, facing}): the layout at the first centre
    within `shift` tiles where it fits whole (walls give way to what stands), its pole wired
    to the nearest pole that stands or is planned. Ghosts and old turrets (`cleared`) do not
    count as in the way; the tiles of those the plan stands on are in `plan.clear` (deconstruct
    them first). `reserve`: the plans whose ground counts (default all; leave the retired out).
    Returns (plan, (x, y)) or (None, reason)."""
    from .layout import Plan
    from .world import World
    world = world or World()
    last = "no spot"
    ground = None   # the other plans' reserved ground, read once (169 spots x every plan file took 80 s)
    for r in range(0, shift + 1, 2):
        for dx in range(-r, r + 1, 2):
            for dy in range(-r, r + 1, 2):
                if max(abs(dx), abs(dy)) != r:
                    continue
                x, y = b["x"] + dx, b["y"] + dy
                desc = (f"Bastion facing {b['facing']} at ({x},{y}): {turrets} gun turrets, two wall rings, "
                        f"a roboport (docs/defense-v3.md). Nests {b.get('nests')}.")
                if ground is None:
                    p = Plan(name, desc, world=world, reserve=reserve)
                    ground = (p.reserved, p.reserved_dir, set(p.ignore))
                else:
                    # quick refusal: a turret, roboport or pole on another plan's or a standing thing's tile
                    ents = bastion_layout(x, y, b["facing"], turrets, belt=belt)
                    if any((t in ground[0] or (t in world.solid and world.solid[t] not in cleared)) and t not in ground[2]
                           for e in ents if e["item"] != "stone-wall"
                           for t in ((e["x"] + i, e["y"] + j) for i in range(e["w"]) for j in range(e["h"]))):
                        last = "blocked"
                        continue   # the same ground without reading the plan files again (Plan never changes it)
                    p = Plan(name, desc, world=world, reserve=())
                    p.reserved, p.reserved_dir, p.ignore = ground[0], ground[1], set(ground[2])
                ents = bastion_layout(x, y, b["facing"], turrets, belt=belt)
                foot = {(e["x"] + i, e["y"] + j) for e in ents for i in range(e["w"]) for j in range(e["h"])}
                p.clear = sorted(t for t in foot if world.solid.get(t) in cleared)
                p.ignore.update(p.clear)
                if not place(p, ents) or p.problems:
                    last = p.problems[0] if p.problems else "blocked"
                    continue
                pole = next((e["x"], e["y"]) for e in reversed(ents) if e["item"] == "medium-electric-pole")
                mine = {t for t, i in p.tiles.items() if p.entities[i]["item"] in POLES}
                there = [t for t, n in world.solid.items() if n in POLES and t not in mine]
                there += [t for t, (_, item) in p.reserved.items() if item in POLES]
                if not there:
                    return None, "no pole to wire to"
                other = min(there, key=lambda t: math.dist(t, pole))
                p.wire(pole, other, reach=9, item="medium-electric-pole")
                if p.problems:
                    last = p.problems[0]
                    continue
                return p, (x, y)
    return None, last


def plan_json(p, meta=None):
    """The plan as plans/NAME.json would hold it (Plan.save's order), without writing it."""
    ranked = sorted(range(len(p.entities)), key=lambda i: p.order[i])
    return {"name": p.name, "description": p.description, **({"defense": meta} if meta else {}),
            "entities": [p.entities[i] for i in ranked]}


def bill(entities):
    out = {}
    for e in entities:
        out[e["item"]] = out.get(e["item"], 0) + 1
    return out


# --- robots carry the magazines --------------------------------------------------------------

AMMO_REQUEST_LUA = r'''
-- Item requests on standing gun turrets that run low, as a player's blueprint with ammunition
-- pasted over them makes: construction robots bring the magazines from the network's storage.
local p = helpers.json_to_table([==[%s]==])
local s, f = game.surfaces[1], game.forces.player
local out = {asked = 0, full = 0, other = 0, pending = 0, outside = 0}
for _, b in ipairs(p.boxes) do
  for _, t in pairs(s.find_entities_filtered{area = {{b[1], b[2]}, {b[3], b[4]}}, name = "gun-turret", force = f, limit = 400}) do
    local inv = t.get_inventory(defines.inventory.turret_ammo)
    local stack = inv and inv[1]
    local have = (stack and stack.valid_for_read) and stack.count or 0
    local item = (stack and stack.valid_for_read) and stack.name or p.item
    if t.item_request_proxy then out.pending = out.pending + 1
    elseif have >= p.low then out.full = out.full + 1
    elseif #s.find_logistic_networks_by_construction_area(t.position, f) == 0 then out.outside = out.outside + 1
    elseif item ~= p.item and have > 0 then out.other = out.other + 1   -- one slot: the kind inside is topped up below
      if p.real then s.create_entity{name = "item-request-proxy", position = t.position, force = f, target = t,
        modules = {{id = {name = item}, items = {in_inventory = {{inventory = defines.inventory.turret_ammo, stack = 0, count = p.fill - have}}}}}} end
    else out.asked = out.asked + 1
      if p.real then s.create_entity{name = "item-request-proxy", position = t.position, force = f, target = t,
        modules = {{id = {name = item}, items = {in_inventory = {{inventory = defines.inventory.turret_ammo, stack = 0, count = p.fill - have}}}}}} end
    end
  end
end
rcon.print(helpers.table_to_json(out))
'''


def ammo_request_lua(boxes, item="piercing-rounds-magazine", low=10, fill=30, real=False, cell=128):
    """The Lua that asks robots to top turrets up (bounded: every box at most `cell` a side)."""
    for b in boxes:
        if b[2] - b[0] > cell or b[3] - b[1] > cell:
            raise ValueError(f"box {b} is larger than {cell} tiles")
    return AMMO_REQUEST_LUA % json.dumps({"boxes": [list(b) for b in boxes], "item": item, "low": low,
                                          "fill": fill, "real": bool(real)})


# --- roboports over the cloud ----------------------------------------------------------------

def lattice_nodes(chunks, margin=32, spacing=SPACING, anchor=ANCHOR, step=8):
    """Lattice nodes whose cell holds a tile of the polluted chunks grown by `margin`."""
    ax, ay = anchor
    nodes = set()
    for cx, cy in chunks:
        for i in range(-margin, 32 + margin + 1, step):
            for j in range(-margin, 32 + margin + 1, step):
                x, y = cx * 32 + i, cy * 32 + j
                nodes.add((round((x - ax) / spacing), round((y - ay) / spacing)))
    return nodes


def node_centre(n, spacing=SPACING, anchor=ANCHOR):
    return anchor[0] + n[0] * spacing, anchor[1] + n[1] * spacing


# --- the audit (world.db, plans/) ------------------------------------------------------------

def _db():
    return sqlite3.connect(f"file:{RUNTIME / 'world.db'}?mode=ro", uri=True)


def plan_turrets(plans_dir=ROOT / "plans"):
    """{(x, y) rounded: plan} and {plan: turret count} for every plan with gun turrets."""
    own, count = {}, {}
    for f in glob.glob(str(plans_dir / "*.json")):
        name = os.path.basename(f)[:-5]
        try:
            p = json.load(open(f, encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for e in p.get("entities", []):
            if e.get("item") == "gun-turret":
                own[(round(e["x"]), round(e["y"]))] = name
                count[name] = count.get(name, 0) + 1
    return own, count


def retire_list(plan_points, bastions, keep_plans=KEEP_PLANS, keep_r=KEEP_R):
    """(plans to retire whole, {plan: turret spots to drop}) for the turret plans: a plan none of
    whose turrets stands within keep_r of a bastion goes; one with some there loses the rest
    (the ammunition lines excepted)."""
    whole, trim = [], {}
    for name, pts in sorted(plan_points.items()):
        if name in keep_plans or not name.startswith(TURRET_PLAN_PREFIXES):
            continue
        far = [p for p in pts if not any(math.dist(p, (b["x"], b["y"])) <= keep_r for b in bastions)]
        if len(far) == len(pts):
            whole.append(name)
        elif far:
            trim[name] = sorted(far)
    return whole, trim


def load_polluters(db):
    q = "select x, y from entity where force = 'player' and name in (%s)" % ",".join("?" * len(POLLUTERS))
    return [(x, y) for x, y in db.execute(q, POLLUTERS)]


def load_nests(path=RUNTIME / "threat-nests.json"):
    try:
        return json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        return []


def audit():
    db = _db()
    turrets = [(x, y) for x, y in db.execute("select x, y from entity where name = 'gun-turret' and force = 'player'")]
    own, count = plan_turrets()
    bastions = fronts(load_nests(), load_polluters(db), ground=dry_ground(db))
    pts = {}
    for k, name in own.items():
        pts.setdefault(name, []).append(k)
    retire, trim = retire_list(pts, bastions)
    print(f"{len(turrets)} gun turrets standing; {sum(count.values())} in {len(count)} plans; "
          f"{sum(1 for t in turrets if (round(t[0]), round(t[1])) not in own)} on no plan")
    for g in groups(turrets)[:25]:
        xs, ys = [turrets[i][0] for i in g], [turrets[i][1] for i in g]
        keep = sum(1 for i in g if any(math.dist(turrets[i], (b["x"], b["y"])) <= KEEP_R for b in bastions))
        print(f"  {len(g):4} turrets  ({min(xs):.0f},{min(ys):.0f})..({max(xs):.0f},{max(ys):.0f})  kept by a bastion {keep}")
    print(f"bastions {len(bastions)}; retire {len(retire)} plans ({sum(count[n] for n in retire)} turrets):")
    print("  " + " ".join(retire))
    print("trim (keep only the turrets inside a bastion): " + ", ".join(f"{n} -{len(v)}/{count[n]}" for n, v in trim.items()))


def dry_ground(db, wet=0.02):
    """ground() for fronts: the bastion's box (walls and roboport) holds under `wet` water tiles."""
    def ground(x, y, facing):
        hw, hh = (14, 16) if facing in ("north", "south") else (16, 14)
        n = db.execute("select count(*) from water where x between ? and ? and y between ? and ?",
                       (x - hw, x + hw, y - hh, y + hh)).fetchone()[0]
        return n <= wet * (2 * hw + 1) * (2 * hh + 1)
    return ground


def sites():
    db = _db()
    for b in fronts(load_nests(), load_polluters(db), ground=dry_ground(db)):
        print(f"bastion ({b['x']},{b['y']}) facing {b['facing']}, site {b['site']}, nests {b['nests']}"
              + ("  NO DRY GROUND within 16" if b.get("no_ground") else ""))


# --- bastions where the losses are (bin/defense3 guard) -------------------------------------
# 2026-12-20: the purple cell (v2-purple-1, 2681 -> 2551 of 2693) and its iron feed
# (v2-feed-p-iron-0, 472/674) were bitten every few minutes by spitter attack groups from the
# nests 280 tiles west, and 3 workers died rebuilding them. The scheduler counted them as the
# interior (schedule.NEST_SAFE: 200+ tiles from every nest) and wanted no turret there; attack
# groups go where the pollution is, however far. What the losses say wins: a plan bitten
# LOSS_MIN times in LOSS_WINDOW minutes gets a bastion on the side the attacks come from.

LOSS_WINDOW = 120    # minutes of director.log the guard reads
LOSS_MIN = 6         # sentinel loss lines (each one attack's bite, seconds apart) on a plan in the window:
                     # one stray group bites 1-4 times; the purple cell took 70+ in an hour
LOSS_LINK = 24       # tiles: losses this close are one site (40 chained the purple cell, a feed 50 tiles
                     # south and the belt between into one site facing the wrong way)
TRAIL = (25, 160)    # tiles: enemies seen this far from a site (and nearer it than any other) are on their way
                     # to it; they give the side the attacks come from
TRAIL_MIN = 20       # enemies summed over the sightings: fewer is a stray group, the nearest source decides
LOSS_REACH = 700     # tiles: nests and attack-group starts this close to a site are where its attacks come from
LOSS_MARGIN = 8      # tiles added each side of the bitten spread: the front a bastion holds
LOSS_PUSH = (0, 10, 20, 30, 40)   # extra tiles out toward the enemy when the first spot does not fit
GUARD_DEDUPE = 35    # tiles: a bastion this close to an existing bastion plan's turrets is already there
GUARD_EVERY = 1200   # seconds between the director's guard passes
GUARD_PREFIX = "bastion-hit-"

LOSS_LINE = re.compile(r"(\d\d):(\d\d):(\d\d) sentinel: lost (.+?) near (-?\d+),(-?\d+) to ([^;]*); rebuilding from (.+)$")
SET_OFF = re.compile(r"(\d\d):(\d\d):(\d\d) sentinel: attack group of (\d+) set off from (-?\d+),(-?\d+)")
SEEN = re.compile(r"(\d\d):(\d\d):(\d\d) enemies near: (.*)$")


def log_tail(path=None, max_bytes=4_000_000):
    """The last lines of director.log (about two hours at 2,000 lines an hour, bounded in bytes)."""
    path = path or RUNTIME / "logs" / "director.log"
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read()
    except OSError:
        return []
    lines = data.decode("utf-8", errors="replace").splitlines()
    return lines[1:] if size > max_bytes else lines


def _age(m, now_s):
    return (now_s - (int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]))) % 86400


def read_hits(lines, minutes=LOSS_WINDOW, now=None):
    """(losses, set_offs, seen) of the last `minutes`: losses = [{x, y, plans, lost, by, age}] (one
    per sentinel line; a line repeated with the builders' names after the plans counts once),
    set_offs = [(x, y, size)] of the attack groups seen leaving their nest, seen = {(x, y): enemies
    summed over the "enemies near" lines}."""
    t = time.localtime(now) if now is not None else time.localtime()
    now_s = t.tm_hour * 3600 + t.tm_min * 60 + t.tm_sec
    losses, seen, offs, near = [], set(), [], {}
    for line in lines:
        m = LOSS_LINE.search(line)
        if m:
            age = _age(m, now_s)
            key = (m[1], m[2], m[3], m[5], m[6])
            if age > minutes * 60 or key in seen:
                continue
            seen.add(key)
            names = [n.strip() for n in m[8].split(":")[0].split(",") if n.strip()]
            losses.append({"x": int(m[5]), "y": int(m[6]), "plans": names, "age": age,
                           "lost": sum(int(n) for n in re.findall(r"(\d+) \S+", m[4])),
                           "by": [b.strip() for b in m[7].split(",")]})
            continue
        m = SET_OFF.search(line)
        if m:
            if _age(m, now_s) <= minutes * 60:
                offs.append((int(m[5]), int(m[6]), int(m[4])))
            continue
        m = SEEN.search(line)
        if m and _age(m, now_s) <= minutes * 60:
            for k, x, y in re.findall(r"(\d+) at (-?\d+),(-?\d+)", m[4]):
                near[(int(x), int(y))] = near.get((int(x), int(y)), 0) + int(k)
    return losses, offs, near


def repeated(losses, n=LOSS_MIN):
    """{plan: {"lines", "lost", "at"}} for the plans bitten at least n times."""
    out = {}
    for h in losses:
        for name in h["plans"]:
            o = out.setdefault(name, {"lines": 0, "lost": 0, "at": []})
            o["lines"] += 1
            o["lost"] += h["lost"]
            o["at"].append((h["x"], h["y"]))
    return {k: v for k, v in out.items() if v["lines"] >= n}


def repeated_plans(minutes=LOSS_WINDOW, n=LOSS_MIN, lines=None, now=None, path=None):
    """Names of the plans with repeated losses to enemies (what schedule.Cover must not call interior)."""
    try:
        losses = read_hits(log_tail(path) if lines is None else lines, minutes, now)[0]
    except Exception:
        return set()
    return set(repeated(losses, n))


def hit_sites(losses, nests, set_offs, seen=None, n=LOSS_MIN, link=LOSS_LINK, reach=LOSS_REACH, trail=TRAIL):
    """Sites bitten again and again: [{centre, points, plans, lines, lost, by, u, source, kind, trail}].
    u (unit vector toward the enemy) comes from the trail: enemies `seen` between trail[0] and
    trail[1] tiles from the site, nearer it than any other site and not on a bitten spot, are the
    groups on their way in (2026-12-20: the purple cell's came from the west, its feed's 90 tiles
    south from the south-west). Without a trail, from the nearest nest (with spawners) or
    attack-group start within `reach`. source: that nest or start, or the one nearest the trail's
    ray. u is None when nothing says where they come from."""
    rep = repeated(losses, n)
    mine = [h for h in losses if any(p in rep for p in h["plans"])]
    pts = [(h["x"], h["y"]) for h in mine]
    every = [(h["x"], h["y"]) for h in losses]
    raw = []
    for g in groups(pts, link):
        if len(g) < n:
            continue
        hs = [mine[i] for i in g]
        raw.append((hs, (sum(h["x"] for h in hs) / len(hs), sum(h["y"] for h in hs) / len(hs))))
    cands = [((float(q["x"]), float(q["y"])), "nest") for q in nests] + [((float(x), float(y)), "group") for x, y, _ in set_offs]
    out = []
    for hs, (cx, cy) in raw:
        tx = ty = w = 0.0
        for (x, y), k in (seen or {}).items():
            d = math.dist((x, y), (cx, cy))
            if not trail[0] <= d <= trail[1] or any(math.dist((x, y), c) < d for _, c in raw if c != (cx, cy)):
                continue
            if any(abs(x - a) <= 15 and abs(y - b) <= 15 for a, b in every):
                continue   # biting something of ours: where they are, not where they come from
            tx, ty, w = tx + k * (x - cx) / d, ty + k * (y - cy) / d, w + k
        near = [c for c in cands if math.dist(c[0], (cx, cy)) <= reach]
        u = src = kind = None
        if w >= TRAIL_MIN and math.hypot(tx, ty) > 0.3 * w:     # the trail agrees on a side
            u = (tx / math.hypot(tx, ty), ty / math.hypot(tx, ty))

            def off_ray(c):
                d = math.dist(c[0], (cx, cy))
                return d * (2 - ((c[0][0] - cx) * u[0] + (c[0][1] - cy) * u[1]) / d)
            if near:
                src, kind = min(near, key=off_ray)
        elif near:
            src, kind = min(near, key=lambda c: math.dist(c[0], (cx, cy)))
            d = math.dist(src, (cx, cy))
            u = ((src[0] - cx) / d, (src[1] - cy) / d) if d >= 1 else None
        plans = sorted({p for h in hs for p in h["plans"] if p in rep})
        out.append({"centre": (round(cx), round(cy)), "points": [(h["x"], h["y"]) for h in hs], "plans": plans,
                    "lines": len(hs), "lost": sum(h["lost"] for h in hs), "by": sorted({b for h in hs for b in h["by"]}),
                    "source": (round(src[0]), round(src[1])) if src else None, "kind": kind, "u": u, "trail": round(w)})
    return sorted(out, key=lambda s: -s["lines"])


def site_bastions(site, front=FRONT, standoff=STANDOFF, margin=LOSS_MARGIN):
    """Bastion stand-points for a hit site: [{x, y, facing, nests, site, u}], on the line `standoff`
    out from the bitten point nearest the source, across the bitten spread."""
    if not site["u"]:
        return []
    ux, uy = site["u"]
    lead = max(site["points"], key=lambda p: p[0] * ux + p[1] * uy)
    return [{"x": round(x), "y": round(y), "facing": cardinal(ux, uy), "nests": [site["source"]],
             "site": site["centre"], "u": site["u"]}
            for x, y in _line(lead, site["u"], site["points"], front, standoff, margin)]


def bastion_centres(plans):
    """{plan: (x, y)}: the turret centre of every bastion and fort plan ({name: entities}): a
    front a laser fort (bin/fort) holds gets no gun bastion beside it."""
    out = {}
    for n, ents in plans.items():
        if n.startswith(("bastion-", "fort-")):
            ts = [(e["x"], e["y"]) for e in ents if e.get("item") in ("gun-turret", "laser-turret")]
            if ts:
                out[n] = (sum(t[0] for t in ts) / len(ts), sum(t[1] for t in ts) / len(ts))
    return out


def next_name(plans, prefix):
    return f"{prefix}{1 + max((int(n[len(prefix):]) for n in plans if n.startswith(prefix) and n[len(prefix):].isdigit()), default=0)}"


def place_pushed(name, b, world=None, push=LOSS_PUSH, **kw):
    """bastion_plan at b, or pushed further toward the enemy (b["u"]) until it fits: (plan, at) or (None, why)."""
    ux, uy = b.get("u") or DIRS[b["facing"]]
    why = "no spot"
    for extra in push:
        p, at = bastion_plan(name, {**b, "x": round(b["x"] + ux * extra), "y": round(b["y"] + uy * extra)}, world=world, **kw)
        if p is not None:
            return p, at
        why = at
    return None, why


def guard(save=False, log=print, minutes=LOSS_WINDOW, n=LOSS_MIN, lines=None, now=None, world=None):
    """Bastions for the plans with repeated losses to enemies. Reads director.log's sentinel lines
    (losses, attack-group starts) of the last `minutes`, groups the bitten spots into sites, finds
    the side the attacks come from (the nearest nest or attack-group start) and puts a bastion
    there unless a bastion plan stands or is planned within GUARD_DEDUPE. save writes
    plans/bastion-hit-N.json with defense.covers = the bitten plans (schedule: the bastion vouches
    for them). Returns [{site, bastion, plan|held_by|why}]."""
    from .powercrit import guard_nests, load
    losses, offs, seen = read_hits(log_tail() if lines is None else lines, minutes, now)
    rep = repeated(losses, n)
    if not rep:
        log(f"guard: no plan lost entities to enemies {n}+ times in {minutes} min")
        return []
    plans = load()
    have, fresh = bastion_centres(plans), set()
    sites = hit_sites(losses, guard_nests([p for v in rep.values() for p in v["at"]], r=LOSS_REACH), offs, seen, n)
    out = []
    try:   # plans the operator holds are not being built: no bastion is laid out for them
        from .autopilot import read_pins
        held = set(read_pins().get("hold") or [])
    except Exception:
        held = set()
    for s in sites:
        head = (f"site {s['centre']} ({', '.join(s['plans'])}): {s['lines']} bites, {s['lost']} entities lost to "
                f"{', '.join(s['by'][:3])}")
        if s["plans"] and all(p in held for p in s["plans"]):
            log(head + "; every plan there is held (config/queue-pins.json): no bastion")
            out.append({"site": s, "why": "held"})
            continue
        if not s["u"]:
            log(head + f"; no nest or attack-group start within {LOSS_REACH} tiles: direction unknown")
            out.append({"site": s, "why": "no source"})
            continue
        for b in site_bastions(s):
            way = f"trail of {s['trail']} enemies" if s["trail"] >= TRAIL_MIN else "nearest source"
            line = head + f"; from {cardinal(*s['u'])} ({way}; {s['kind']} {s['source']}): bastion ({b['x']},{b['y']}) facing {b['facing']}"
            # a bastion planned in this pass is a neighbour on the same line, not a stand-in (one 31 tiles
            # away after its shift held the other half of the purple front)
            near = [k for k, c in have.items() if math.dist(c, (b["x"], b["y"])) < (GUARD_DEDUPE if k not in fresh else 20)]
            if near:
                log(line + f"; held by {', '.join(near)} (bites go on: is it built, fed, big enough?)")
                out.append({"site": s, "bastion": b, "held_by": near})
                continue
            rec = {"site": s, "bastion": b}
            if save:
                name = next_name(plans, GUARD_PREFIX)
                p, at = place_pushed(name, b, world=world)
                if p is not None and in_nest_reach(at):
                    # bastion-hit-35/36 (2026-12-21) were laid 25 tiles from a big worm: 13 builders
                    # died there in 20 minutes and no turret stood. That ground is bin/assault's.
                    p, at = None, f"({at[0]:.0f},{at[1]:.0f}) lies within a nest's reach: nobody builds there (bin/assault order {s['source'][0]:.0f},{s['source'][1]:.0f})"
                if p is None:
                    line += f"  -> {name}: {at}"
                    rec["why"] = at
                else:
                    p.description += f" Guards {', '.join(s['plans'])}: {s['lines']} bites in {minutes} min (bin/defense3 guard)."
                    p.save(defense={"kind": "bastion", "covers": s["plans"], "source": list(s["source"]),
                                    "bites": s["lines"], "lost": s["lost"]})
                    plans[name] = p.entities
                    have[name] = at
                    fresh.add(name)
                    rec["plan"] = name
                    line += f"  -> plans/{name}.json at {at}, {len(p.entities)} entities"
            log(line)
            out.append(rec)
    return out


NEST_KEEP = 12           # tiles a bastion's pieces reach out from its centre


def in_nest_reach(at, grid=None):
    """Would a bastion centred here have a piece within robots.ENEMY_REACH of a spawner or worm the
    map knows (where no builder is sent)?"""
    from . import robots
    grid = robots.enemy_grid() if grid is None else grid
    return any(robots.unsafe((at[0] + dx, at[1] + dy), grid)
               for dx in (-NEST_KEEP, 0, NEST_KEEP) for dy in (-NEST_KEEP, 0, NEST_KEEP))


_GUARD = {"thread": None}


def guard_tick(log=print):
    """The director's call (every GUARD_EVERY s): guard(save=True) in a background thread, so a
    placement search (up to ~15 s when a new bastion is laid out) never holds the director's pass.
    Reads files only (director.log, plans/, world.db, runtime/*.json) and writes plans/bastion-hit-N.json.
    Returns False while the last pass still runs."""
    import threading
    t = _GUARD["thread"]
    if t is not None and t.is_alive():
        return False

    def run():
        try:
            guard(save=True, log=log)
        except Exception as error:   # the director goes on; the next pass tries again
            log(f"error {error!r}"[:300])
    _GUARD["thread"] = threading.Thread(target=run, name="defense3-guard", daemon=True)
    _GUARD["thread"].start()
    return True


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "audit"
    if cmd == "audit":
        audit()
    elif cmd == "sites":
        sites()
    elif cmd == "research":
        for name, dps, mags, secs in research():
            print(f"{name:26} {dps:6.1f} dps/turret on a big biter  {mags:5.1f} magazines a kill  "
                  f"12 turrets vs 30 big biters {secs:5.1f} s")
    elif cmd == "layout":
        x, y, facing = int(argv[2]), int(argv[3]), argv[4]
        n = int(argv[5]) if len(argv) > 5 else TURRETS
        ents = bastion_layout(x, y, facing, n, belt="--belt" in argv)
        print(bill(ents))
    elif cmd == "save":
        # save NAME X Y FACING [N]: the bastion plan into plans/NAME.json (layout.Plan.save)
        name, x, y, facing = argv[2], int(argv[3]), int(argv[4]), argv[5]
        n = int(argv[6]) if len(argv) > 6 else TURRETS
        p, at = bastion_plan(name, {"x": x, "y": y, "facing": facing}, n)
        if p is None:
            raise SystemExit(f"{name}: {at}")
        print(p.save(), len(p.entities), "entities at", at, bill(p.entities))
    elif cmd == "guard":
        # guard [--save] [--minutes M] [--min N]: bastions where the losses are
        mins = int(argv[argv.index("--minutes") + 1]) if "--minutes" in argv else LOSS_WINDOW
        k = int(argv[argv.index("--min") + 1]) if "--min" in argv else LOSS_MIN
        guard(save="--save" in argv, minutes=mins, n=k)
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv)
