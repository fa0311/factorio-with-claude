"""Handing in: where a worker that is done puts what it carries.

A worker never leaves with items and never lays them on the ground, so every worker that
finishes needs a place for them. Until 2026-12-19 all of them walked to the same two return
chests; when those were full the workers stood on the chests' standing spots for good, the
next ones found "no path" to a spot packed with people (the pathfinder counts characters as
walls: lua/modules/crew.lua LOOSE), and 73 workers with 17,900 ore and 12,500 plates idled at
the base. Now:

  - an item that has depot chests of its own (config/depots.json "item") goes into those, the
    ones nearest to home first: plates end up where the builders pay from;
  - ore goes where it is smelted: into the furnaces that smelt it (`feed`, the emptiest
    first, from runtime/world.db's machine table), coal into the furnaces' fuel (`refuel`).
    Ore never goes into a mixed chest: it would fill them and the builders cannot use it;
  - the rest (and plates when their depots are full) goes to the return chests and the early
    chests, nearest first, only where the game says there is room (one bounded query for all
    depot chests, kept for 10 s);
  - nobody walks onto a standing spot: within 2.5 tiles of it is close enough (reach is 10);
  - when the return chests run low, a block of 16 wooden chests is planned on free ground,
    put first in the build queue and written into config/depots.json (`more_room`), sized
    from what the waiting workers carry.

  route(pos, items, depots, room, bad, ovens)   -> (commands, items with no place yet)
"""
import json
import math
import time

from . import rcon
from .paths import ROOT, write_atomic

DEPOTS = ROOT / "config" / "depots.json"
PLANS = ROOT / "plans"
HOME = (5, -16)          # build.SPAWN
PARK = (14, 2)           # open ground where workers wait that cannot hand in: off every standing spot and site
NEAR = 2.5               # how close to a standing spot is close enough
STACK = 50               # items a stack is taken to hold when the room for mixed items is estimated
LOW_SHARE = 0.25         # of the mixed chests' stacks kept free: below that more are built
FIRST_SITES = [(20 + 10 * i, y) for y in (-7, -3, 2, 6) for i in range(3)]   # the blocks laid out so far
SITE_SHARE = 0.05        # return blocks go no farther from home than this share of the factory's span
ORES = {"iron-ore": "iron-plate", "copper-ore": "copper-plate", "stone": "stone-brick"}
FUEL = "coal"
AMMO = {"firearm-magazine", "piercing-rounds-magazine", "uranium-rounds-magazine"}   # into the gun turrets
LOAD = 20                # magazines one turret takes from a worker (beyond what it holds, it waits for a hauler)
CELL = 24                # furnaces are fed by groups this many tiles wide (a feed searches that radius)
FILL = 40                # ore one furnace takes from a worker (its source slot holds 50)
BURN = 20                # coal one furnace takes into its fuel slot
FED = 150                # seconds a fed furnace group counts as full (a stone furnace smelts 40 ore in 128 s)
ORE_SHARE = 0.02         # of the free mixed stacks a worker's left-over ore may take (no furnace or ore chest has room)
FAR_SHARE = 1 / 3        # furnace groups farther than this share of the factory's span are not walked to
_cache = {}
_fed = {}                # furnace group key -> [(until, items)] given to it a moment ago


def generic(depot):
    """A chest that takes anything: marked "returns", or one of the early chests without an item."""
    return bool(depot.get("returns")) or "item" not in depot


def load():
    return json.loads(DEPOTS.read_text(encoding="utf-8"))


def room(depots, now=None, fresh=False):
    """Per depot chest {"free": empty stacks, "fit": how many of its own item still go in,
    "there": it stands}. One query for the given chests (a position each, nothing is searched),
    kept for 10 s; the caller's reservations (route) are kept with it."""
    now = time.time() if now is None else now
    key = len(depots)
    if not fresh and _cache.get("key") == key and now < _cache.get("until", 0):
        return _cache["room"]
    payload = json.dumps([[d["chest"][0], d["chest"][1], d.get("item") or ""] for d in depots])
    out = rcon.lua(r'''
local out = {}
for i, c in ipairs(helpers.json_to_table([==[''' + payload + r''']==])) do
  local chest = game.surfaces[1].find_entities_filtered{position = {c[1], c[2]}, type = {"container", "logistic-container"}}[1]
  local r = {free = 0, fit = 0, there = chest ~= nil}
  if chest then
    local inv = chest.get_inventory(defines.inventory.chest)
    r.free = inv.count_empty_stacks()
    if c[3] ~= "" and prototypes.item[c[3]] then r.fit = inv.get_insertable_count(c[3]) end
  end
  out[i] = r
end
rcon.print(helpers.table_to_json(out))''').strip()
    got = json.loads(out or "[]")
    if not isinstance(got, list) or len(got) != len(depots):
        got = [{"free": 0, "fit": 0, "there": True} for _ in depots]
    _cache.update(key=key, until=now + 10, room=got)
    return got


def ovens(now=None):
    """Furnace groups that can take ore: [{key, x, y, name, product, n}] from world.db (the
    director refreshes its machine table every 15 s), furnaces with a full output left out;
    kept for 30 s. What was given to a group a moment ago (FED) is taken off its room."""
    now = time.time() if now is None else now
    if now < _cache.get("ovens_until", 0):
        groups = _cache["ovens"]
    else:
        from . import world
        db = world.connect()
        try:
            rows = db.execute("select name, x, y, recipe from machine where type = 'furnace' "
                              "and recipe is not null and coalesce(status, '') != 'full_output'").fetchall()
            rows += db.execute("select name, x, y, 'ammo' from machine where type = 'ammo-turret'").fetchall()
        finally:
            db.close()
        groups = group_ovens(rows)
        _cache.update(ovens=groups, ovens_until=now + 30)
    for key in list(_fed):
        _fed[key] = [f for f in _fed[key] if f[0] > now]
    return [dict(g, used=sum(n for _, n in _fed.get(g["key"], ()))) for g in groups]


def group_ovens(rows):
    """[(name, x, y, product)] -> furnace groups of CELL tiles, a group per furnace kind and product."""
    cells = {}
    for name, x, y, product in rows:
        key = (name, product, math.floor(x / CELL), math.floor(y / CELL))
        cells.setdefault(key, []).append((x, y))
    out = []
    for (name, product, cx, cy), spots in cells.items():
        out.append({"key": f"{name}:{product}:{cx}:{cy}", "name": name, "product": product, "n": len(spots),
                    "x": round(sum(p[0] for p in spots) / len(spots), 1), "y": round(sum(p[1] for p in spots) / len(spots), 1)})
    return out


def fed(key, n, now=None):
    """Note that n items were sent to a furnace group (it counts as that much fuller for FED s)."""
    now = time.time() if now is None else now
    _fed.setdefault(key, []).append((now + FED, n))


def route(pos, items, depots, room_, bad=(), ovens_=(), now=None):
    """Commands that put `items` {name: count} away, starting at `pos`, and what is left over
    {name: count} because nothing has room for it yet. `room_` (see room) is reduced by what
    this worker will bring, so the next worker is sent elsewhere; so are the furnace groups
    `ovens_` (see ovens). `bad`: standing spots (x, y) to avoid (a walk there failed)."""
    bad = [tuple(b) for b in bad]
    visits, left = [], {}
    far = span() * FAR_SHARE

    def ok(spot):   # a failed walk names its goal rounded to whole tiles
        return not any(abs(spot[0] - b[0]) <= 1 and abs(spot[1] - b[1]) <= 1 for b in bad)

    def to_ovens(item, n, want, fill):
        """Spread n of item over the furnace groups `want` picks, nearest first. Returns what is left."""
        groups = [g for g in ovens_ if want(g) and ok((g["x"], g["y"]))
                  and math.dist(pos, (g["x"], g["y"])) <= far and g["n"] * fill - g["used"] > 0]
        groups.sort(key=lambda g: math.dist(pos, (g["x"], g["y"])))
        for g in groups:
            if n <= 0:
                break
            got = min(n, g["n"] * fill - g["used"])
            g["used"] += got
            fed(g["key"], got, now)
            n -= got
            visits.append(("oven", g, item))
        return n

    def to_own(item, n):
        """Into the depot chests of this item, the ones at home first. Returns what is left."""
        own = [i for i, d in enumerate(depots) if d.get("item") == item and not generic(d)
               and room_[i]["fit"] > 0 and ok(d["stand"])]
        # the chests at home first (that is where builders pay), a far detour counts a quarter
        own.sort(key=lambda i: math.dist(depots[i]["chest"], HOME) + math.dist(pos, depots[i]["chest"]) / 4)
        for i in own:
            if n <= 0:
                break
            got = min(n, room_[i]["fit"])
            room_[i]["fit"] -= got
            room_[i]["free"] = max(0, room_[i]["free"] - math.ceil(got / 100))
            n -= got
            visits.append(("chest", i, item))
        return n

    for item, n in sorted(items.items(), key=lambda kv: -kv[1]):
        if item in ORES:
            n = to_ovens(item, n, lambda g, p=ORES[item]: g["product"] == p, FILL)
            n = to_own(item, n)   # or the depot chests of that ore (stone for the builders), never a mixed chest
            if n > 0:
                left[item] = n
            continue
        if item == FUEL:
            n = to_ovens(item, n, lambda g: g["name"] == "stone-furnace" or g["name"] == "steel-furnace", BURN)
        if item in AMMO:
            # the turrets nearby take what they have room for; how much that is only the game
            # knows, so the rest is planned into chests as well (a store finds less to put)
            to_ovens(item, n, lambda g: g["product"] == "ammo", LOAD)
        n = to_own(item, n)
        if n > 0:
            left[item] = n
    # Ore takes mixed room only in small amounts (what one worker mined by the way): at most
    # ORE_SHARE of the free mixed stacks, so ore never fills the chests the builders draw from.
    free = sum(room_[i]["free"] for i, d in enumerate(depots) if generic(d))
    ore = {i: n for i, n in left.items() if i in ORES}
    small_ore = sum(math.ceil(n / STACK) for n in ore.values()) <= ORE_SHARE * free
    mixed_items = {i: n for i, n in left.items() if i not in ORES or small_ore}
    need = sum(math.ceil(n / STACK) for n in mixed_items.values())
    if need:
        mixed = [i for i, d in enumerate(depots) if generic(d) and room_[i]["free"] > 0 and ok(d["stand"])]
        mixed.sort(key=lambda i: math.dist(pos, depots[i]["chest"]))
        for i in mixed:
            if need <= 0:
                break
            got = min(need, room_[i]["free"])
            room_[i]["free"] -= got
            need -= got
            visits.append(("chest", i, None))
        if need <= 0:
            left = {i: n for i, n in left.items() if i not in mixed_items}
    cmds, at, stand = [], tuple(pos), None

    def spot(v):
        return (v[1]["x"], v[1]["y"]) if v[0] == "oven" else tuple(depots[v[1]]["stand"])
    while visits:
        visits.sort(key=lambda v: math.dist(at, spot(v)))
        kind, ref, item = visits.pop(0)
        if kind == "oven":
            at, stand = spot((kind, ref)), None
            cmds.append({"type": "walk", "x": ref["x"], "y": ref["y"], "radius": CELL / 2})
            if item in AMMO:
                cmds.append({"type": "feed", "x": ref["x"], "y": ref["y"], "radius": CELL, "entity": ref["name"],
                             "item": item, "max": LOAD, "give": LOAD})
            elif item == FUEL:
                cmds.append({"type": "refuel", "x": ref["x"], "y": ref["y"], "radius": CELL, "item": FUEL,
                             "min": BURN, "give": BURN})
            else:
                cmds.append({"type": "feed", "x": ref["x"], "y": ref["y"], "radius": CELL, "entity": ref["name"],
                             "item": item, "recipe": ref["product"], "max": 50 - FILL, "give": 50})
            continue
        d = depots[ref]
        if tuple(d["stand"]) != stand:
            stand = at = tuple(d["stand"])
            cmds.append({"type": "walk", "x": stand[0], "y": stand[1], "radius": NEAR})
        cmd = {"type": "store", "x": d["chest"][0], "y": d["chest"][1], "skip": True}
        if item:
            cmd["item"] = item
        cmds.append(cmd)
    return cmds, left


def block_entries(x, y, name=None):
    """The 16 chests of a return block whose top-left tile is x,y: two rows of eight with the
    standing spot between them. -> (chest tiles, depot entries)."""
    tiles = [(x + i, y + j) for j in (0, 2) for i in range(8)]
    stand = [x + 4, y + 1.5]
    extra = {"plan": name} if name else {}
    return tiles, [dict({"item": "returns", "chest": [tx + 0.5, ty + 0.5], "stand": stand, "returns": True}, **extra)
                   for tx, ty in tiles]


def _queue_first(name, force, why):
    queue_file = ROOT / "config" / "build-queue.json"
    queue = json.loads(queue_file.read_text(encoding="utf-8")) if queue_file.exists() else []
    if name not in queue:
        queue.insert(0, name)
        write_atomic(queue_file, json.dumps(queue, ensure_ascii=False) + "\n")
    if force:
        force(name, why)


def _save_depots(depots):
    write_atomic(DEPOTS, "[\n" + ",\n".join(" " + json.dumps(d, ensure_ascii=False) for d in depots) + "\n]\n")


def adopt(log=print, force=None):
    """Return blocks registered in config/depots.json without a plan (a plan file was removed or
    never written) get their plan back, so the chests that were counted on are built. Returns
    the plan names written."""
    from .layout import Plan
    depots = load()
    planned = set()
    for path in PLANS.glob("returns-*.json"):
        for e in json.loads(path.read_text(encoding="utf-8")).get("entities", []):
            planned.add((e["x"], e["y"]))
    made = []
    for x, y in sites():
        tiles, entries = block_entries(x, y)
        mine = {tuple(e["chest"]) for e in entries}
        if not any(tuple(d["chest"]) in mine for d in depots) or any((tx + 0.5, ty + 0.5) in planned for tx, ty in tiles):
            continue
        have = {p.stem for p in PLANS.glob("returns-*.json")}
        number = next(n for n in range(1, 100) if f"returns-{n}" not in have)
        plan = Plan(f"returns-{number}", f"Return chests at ({x},{y}): where workers hand in what they carry.")
        for tx, ty in tiles:
            plan.add("wooden-chest", tx, ty, optional=True)
        plan.save()
        for d in depots:
            if tuple(d["chest"]) in mine:
                d["plan"] = plan.name
        _save_depots(depots)
        _queue_first(plan.name, force, "return chests counted on but never planned")
        planned |= {(tx + 0.5, ty + 0.5) for tx, ty in tiles}
        made.append(plan.name)
        log(f"handin: return chests at {x},{y} were registered without a plan; {plan.name} is queued first")
    return made


def more_room(log=print, force=None, need=0):
    """Plan blocks of return chests for `need` more stacks (one block at least) on the first
    free sites, put them first in the build queue and register their chests as depots (a
    chest that is not built yet is skipped by `store` and holds no stock). Returns the plan
    names (none when no site is free)."""
    from .layout import Plan
    made = []
    for _ in range(max(1, math.ceil(need / 256))):
        have = {p.stem for p in PLANS.glob("returns-*.json")}
        depots = load()
        chests = {tuple(d["chest"]) for d in depots}
        number = next(n for n in range(1, len(have) + 2) if f"returns-{n}" not in have)
        for x, y in sites():
            tiles, entries = block_entries(x, y, f"returns-{number}")
            if any(tuple(e["chest"]) in chests for e in entries):
                continue
            plan = Plan(f"returns-{number}", f"Return chests at ({x},{y}): where workers hand in what they carry.")
            if not all(plan.add("wooden-chest", tx, ty, optional=True) for tx, ty in tiles):
                continue
            plan.save()
            _save_depots(depots + entries)
            _queue_first(plan.name, force, "the return chests are full")
            _cache.clear()
            made.append(plan.name)
            log(f"handin: the return chests are nearly full; {plan.name} (16 wooden chests at {x},{y}) is queued first")
            break
        else:
            log("handin: the return chests are nearly full and no site for more is free (agent/handin.py sites)")
            break
    return made


def coming(depots, room_):
    """Stacks of room in return chests that are registered and not built yet."""
    return 16 * sum(1 for d, r in zip(depots, room_) if generic(d) and not r.get("there"))


def want(carried, depots, room_):
    """Stacks of mixed room still to plan for what waiting workers carry ({item: n} summed):
    what has no depot chest of its own with room, over what the mixed chests have or will have.
    Ore and coal do not count: they go into the furnaces."""
    need = 0
    for item, n in carried.items():
        if item in ORES or item == FUEL:
            continue
        fit = sum(r["fit"] for d, r in zip(depots, room_) if d.get("item") == item and not generic(d))
        need += math.ceil(max(0, n - fit) / STACK)
    return need + reserve(depots) - low(depots, room_) - coming(depots, room_)


def reserve(depots):
    """Free stacks the mixed chests should keep: LOW_SHARE of all they hold (built or coming)."""
    return math.ceil(LOW_SHARE * 16 * sum(1 for d in depots if generic(d)))


def span():
    """The factory's span in tiles (agent/extent.py); a fallback when there are no plans."""
    try:
        from . import extent
        return extent.extent()["span"]
    except (Exception, SystemExit):
        return 1000.0


def sites():
    """Top-left tiles of return blocks: the ones laid out first, then rows further out on the
    same grid (blocks 10 tiles apart, rows 4 apart), nearest home first, as far as
    SITE_SHARE of the factory's span. A site something stands on is skipped by more_room."""
    reach = span() * SITE_SHARE
    out = list(FIRST_SITES)
    grid = [(20 + 10 * i, 10 + 4 * j) for i in range(int(reach // 10) + 1) for j in range(int(reach // 4) + 1)]
    grid += [(20 + 10 * i, y) for i in range(3, int(reach // 10) + 1) for y in (-7, -3, 2, 6)]
    grid = [g for g in grid if g not in out and math.dist(g, HOME) <= reach]
    return out + sorted(grid, key=lambda g: math.dist(g, HOME))


def low(depots, room_):
    """Free stacks left in the mixed chests."""
    return sum(room_[i]["free"] for i, d in enumerate(depots) if generic(d))
