"""Handing in: where a worker that is done puts what it carries.

A worker never leaves with items and never lays them on the ground, so every worker that
finishes needs a chest with room. Until 2026-12-19 all of them walked to the same seven
return chests; when those were full the workers stood on the chests' standing spots for
good, the next ones found "no path" to a spot packed with people, and the builder names ran
out. Now:

  - an item that has depot chests of its own (config/depots.json "item") goes into those, the
    ones nearest to home first: scrapped plates end up where builders pay from;
  - the rest goes to the return chests and the early chests, nearest first, only where the
    game says there is room (one bounded query for all depot chests, kept for 10 s);
  - nobody walks onto a standing spot: within 2.5 tiles of it is close enough (reach is 10);
  - when the return chests run low, a block of 16 wooden chests is planned on free ground,
    put first in the build queue and written into config/depots.json (`more_room`).

  route(pos, items, depots, room)   -> (commands, items no chest has room for)
"""
import json
import math
import time

from . import rcon
from .paths import ROOT, write_atomic

DEPOTS = ROOT / "config" / "depots.json"
PLANS = ROOT / "plans"
HOME = (5, -16)          # build.SPAWN
PARK = (40, -3)          # open ground where workers wait that cannot hand in: off every standing spot
NEAR = 2.5               # how close to a standing spot is close enough
STACK = 50               # items a stack is taken to hold when the room for mixed items is estimated
LOW = 48                 # free stacks in the mixed chests below which more are built
BLOCKS = 12              # blocks of return chests at most (16 wooden chests, 256 stacks each)
SITES = [(20 + 10 * i, y) for y in (-7, -3, 2, 6) for i in range(3)]
_cache = {}


def generic(depot):
    """A chest that takes anything: marked "returns", or one of the early chests without an item."""
    return bool(depot.get("returns")) or "item" not in depot


def load():
    return json.loads(DEPOTS.read_text(encoding="utf-8"))


def room(depots, now=None, fresh=False):
    """Per depot chest {"free": empty stacks, "fit": how many of its own item still go in}.
    One query for the given chests (a position each, nothing is searched), kept for 10 s; the
    caller's reservations (route) are kept with it."""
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
        got = [{"free": 0, "fit": 0} for _ in depots]
    _cache.update(key=key, until=now + 10, room=got)
    return got


def route(pos, items, depots, room_, bad=()):
    """Commands that put `items` {name: count} away, starting at `pos`, and what is left over
    {name: count} because no chest has room. `room_` (see room) is reduced by what this worker
    will bring, so the next worker is sent elsewhere. `bad`: standing spots (x, y) to avoid
    (a walk there failed)."""
    bad = {tuple(b) for b in bad}
    visits, left = [], {}
    for item, n in sorted(items.items(), key=lambda kv: -kv[1]):
        own = [i for i, d in enumerate(depots) if d.get("item") == item and not generic(d)
               and room_[i]["fit"] > 0 and tuple(d["stand"]) not in bad]
        # the chests at home first (that is where builders pay), a far detour counts a quarter
        own.sort(key=lambda i: math.dist(depots[i]["chest"], HOME) + math.dist(pos, depots[i]["chest"]) / 4)
        for i in own:
            if n <= 0:
                break
            got = min(n, room_[i]["fit"])
            room_[i]["fit"] -= got
            room_[i]["free"] = max(0, room_[i]["free"] - math.ceil(got / 100))
            n -= got
            visits.append((i, item))
        if n > 0:
            left[item] = n
    need = sum(math.ceil(n / STACK) for n in left.values())
    if need:
        mixed = [i for i, d in enumerate(depots) if generic(d) and room_[i]["free"] > 0 and tuple(d["stand"]) not in bad]
        mixed.sort(key=lambda i: math.dist(pos, depots[i]["chest"]))
        for i in mixed:
            if need <= 0:
                break
            got = min(need, room_[i]["free"])
            room_[i]["free"] -= got
            need -= got
            visits.append((i, None))
        if need <= 0:
            left = {}
    cmds, at, stand = [], tuple(pos), None
    while visits:
        visits.sort(key=lambda v: math.dist(at, depots[v[0]]["stand"]))
        i, item = visits.pop(0)
        d = depots[i]
        if tuple(d["stand"]) != stand:
            stand = at = tuple(d["stand"])
            cmds.append({"type": "walk", "x": stand[0], "y": stand[1], "radius": NEAR})
        cmd = {"type": "store", "x": d["chest"][0], "y": d["chest"][1], "skip": True}
        if item:
            cmd["item"] = item
        cmds.append(cmd)
    return cmds, left


def block_entries(x, y):
    """The 16 chests of a return block whose top-left tile is x,y: two rows of eight with the
    standing spot between them. -> (chest tiles, depot entries)."""
    tiles = [(x + i, y + j) for j in (0, 2) for i in range(8)]
    stand = [x + 4, y + 1.5]
    return tiles, [{"item": "returns", "chest": [tx + 0.5, ty + 0.5], "stand": stand, "returns": True} for tx, ty in tiles]


def more_room(log=print, force=None, need=0):
    """Plan blocks of return chests for `need` more stacks (one block at least) on the first
    free sites, put them first in the build queue and register their chests as depots (a
    chest that is not built yet is skipped by `store` and holds no stock). Returns the plan
    names (none when no site is free or BLOCKS is reached)."""
    from .layout import Plan
    made = []
    for _ in range(max(1, math.ceil(need / 256))):
        have = {p.stem for p in PLANS.glob("returns-*.json")}
        if len(have) >= BLOCKS:
            break
        depots = load()
        chests = {tuple(d["chest"]) for d in depots}
        number = next(n for n in range(1, BLOCKS + 2) if f"returns-{n}" not in have)
        for x, y in SITES:
            tiles, entries = block_entries(x, y)
            if any(tuple(e["chest"]) in chests for e in entries):
                continue
            plan = Plan(f"returns-{number}", f"Return chests at ({x},{y}): where workers hand in what they carry.")
            if not all(plan.add("wooden-chest", tx, ty, optional=True) for tx, ty in tiles):
                continue
            plan.save()
            write_atomic(DEPOTS, "[\n" + ",\n".join(" " + json.dumps(d, ensure_ascii=False) for d in depots + entries) + "\n]\n")
            queue_file = ROOT / "config" / "build-queue.json"
            queue = json.loads(queue_file.read_text(encoding="utf-8")) if queue_file.exists() else []
            if plan.name not in queue:
                queue.insert(0, plan.name)
                write_atomic(queue_file, json.dumps(queue, ensure_ascii=False) + "\n")
            if force:
                force(plan.name, "the return chests are full")
            _cache.clear()
            made.append(plan.name)
            log(f"handin: the return chests are nearly full; {plan.name} (16 wooden chests at {x},{y}) is queued first")
            break
        else:
            log("handin: the return chests are nearly full and no site for more is free (agent/handin.py SITES)")
            break
    return made


def coming(depots, room_):
    """Stacks of room in return chests that are registered and not built yet."""
    return 16 * sum(1 for d, r in zip(depots, room_) if generic(d) and not r.get("there"))


def want(carried, depots, room_):
    """Stacks of mixed room still to plan for what waiting workers carry ({item: n} summed):
    what has no depot chest of its own with room, over what the mixed chests have or will have."""
    need = 0
    for item, n in carried.items():
        fit = sum(r["fit"] for d, r in zip(depots, room_) if d.get("item") == item and not generic(d))
        need += math.ceil(max(0, n - fit) / STACK)
    return need + LOW - low(depots, room_) - coming(depots, room_)


def low(depots, room_):
    """Free stacks left in the mixed chests."""
    return sum(room_[i]["free"] for i, d in enumerate(depots) if generic(d))
