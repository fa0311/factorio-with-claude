"""Tidy: find and remove what makes workers stuck or clutters the view.

  bin/tidy survey          everything below as a list with reasons (read-only; a few bounded
                           RCON calls: the orphans one by one, litter and remnants per base box)
  bin/tidy run --dry       what `run` would do, as a list (always read this first)
  bin/tidy run             do what is safe, with at most two helpers: pick up ground items, fell
                           trees and rocks in the walkways, scrap orphans that nothing uses
                           (--wrecks: the crash-site wreckage in the walkways too)
  bin/tidy walk [PLAN...]  walkability: every entity of the plans (default: the queued ones)
                           must have a standing spot that builders reach from the depots once
                           everything planned stands; lists traps (enclosed pockets)
  bin/tidy pockets         enclosed pockets in what stands today, with the cheapest opening
  bin/tidy stuck           where workers got stuck (runtime/logs/director.log, crew status)
  bin/tidy check           compare the walk grid with the game at 300 random spots

What counts as what (docs/tidy.md):
  orphan    stands, is ours, and no plan file builds on its spot. Kept when it is a depot or
            roster chest, a defence (bin/perimeter moves turrets), placed by a human player, or
            connected to something that works; the rest is scrapped by `run`.
  pocket    free ground that cannot be reached from the depots. A builder that stands in one
            when the last piece closes it cannot walk out ("walk: blocked").
  walkway   ground within 2 tiles of our buildings: trees and rocks there are felled.

The walk grid has two nodes per tile (tile centres and tile edges), so the gaps the game
leaves between machines count: two assemblers side by side are passable, a row of pipes or
chests is a wall, belts are no obstacle. It is a little stricter than the game (a worker is
taken as 0.5 wide, not 0.4), so what it calls reachable is reachable.
"""
import json
import math
import re
import sys
from array import array
from collections import Counter, deque

from . import rcon
from .paths import ROOT, RUNTIME

PLANS = ROOT / "plans"
QUEUE = ROOT / "config" / "build-queue.json"
DEPOTS = ROOT / "config" / "depots.json"
ROSTER = ROOT / "config" / "roster.json"
LOG = RUNTIME / "logs" / "director.log"
PROTOS = RUNTIME / "tidy-protos.json"
STREAMER = "Claude"    # the streamed player: what it places is ours, not a human's
SPAWN = (5, -16)       # where builders appear (build.SPAWN)
HALF = 0.25            # half the width a worker is taken to have (the game: 0.2)
REACH = 7.5            # build.REACH: a builder places from this far
CLEAR = 2              # nodes (1 tile) of free ground around a standing spot (build.CLEARANCE)
WALKWAY = 2.0          # trees this close to our buildings are in the way
ROCKS = 6.0            # rocks and wreckage this close (they are wide, and workers snag on their corners)
NO_COLLIDE_TYPES = {"transport-belt", "corpse", "resource", "item-entity", "straight-rail", "curved-rail-a",
                    "curved-rail-b", "half-diagonal-rail", "rail-ramp", "fish", "character"}
DEFENCES = {"gun-turret", "laser-turret", "flamethrower-turret", "stone-wall", "radar", "gate"}
CONSUMERS = ["inserter", "assembling-machine", "furnace", "lab", "mining-drill", "radar", "pump", "electric-turret",
             "rocket-silo", "beacon", "roboport"]


def _list(v):
    return v if isinstance(v, list) else []  # an empty Lua table comes back as {}


def half(v):
    return round(v * 2)


# --- what the plans and configs own --------------------------------------------------------

def plan_files():
    out = {}
    for path in sorted(PLANS.glob("*.json")):
        try:
            out[path.stem] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise SystemExit(f"cannot read {path.name} (being written?); try again")
    return out


def owned_spots(plans=None):
    """{(2x, 2y): [plan names]} of every spot a plan builds on (any tier counts)."""
    out = {}
    for name, plan in (plans or plan_files()).items():
        for e in plan["entities"]:
            out.setdefault((half(e["x"]), half(e["y"])), []).append(name)
    return out


def config_chests():
    """{(2x, 2y): why} of chests the builders or a rostered worker use."""
    out = {}
    for d in json.loads(DEPOTS.read_text(encoding="utf-8")):
        why = "depot" + (" (old)" if d.get("old") else "") + (f" for {d['item']}" if d.get("item") else " (HQ)")
        out[(half(d["chest"][0]), half(d["chest"][1]))] = why
    try:
        roster = json.loads(ROSTER.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        roster = {}
    for who, spec in roster.items():
        for c in spec.get("job", []):
            if c.get("type") in ("take", "store", "put") and "x" in c:
                out.setdefault((half(c["x"]), half(c["y"])), f"roster job of {who}")
    try:  # the armoury chests of bin/arsenal (docs/arsenal.md)
        for c in json.loads((ROOT / "runtime" / "arsenal.json").read_text(encoding="utf-8")).get("chests", []):
            out.setdefault((half(c["x"]), half(c["y"])), f"armoury ({c['item']})")
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return out


def queued():
    try:
        return json.loads(QUEUE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def db():
    from . import world
    return world.connect()


# --- prototypes: collision boxes and whether a worker collides -----------------------------

def protos(names):
    """{name: {"player": bool, "box": [x1, y1, x2, y2]}} for entity or item names, from the
    game once and then from runtime/tidy-protos.json (prototype reads only)."""
    try:
        cache = json.loads(PROTOS.read_text())
    except (OSError, ValueError):
        cache = {}
    missing = sorted(set(names) - set(cache))
    if missing:
        try:
            got = json.loads(rcon.lua(r'''
local out = {}
for _, n in ipairs(helpers.json_to_table([==[''' + json.dumps(missing) + r''']==])) do
  local p = prototypes.entity[n]
  if not p then
    local item = prototypes.item[n]
    p = item and item.place_result
  end
  if p then
    local b = p.collision_box
    out[n] = {player = p.collision_mask.layers["player"] and true or false, type = p.type,
              box = {b.left_top.x, b.left_top.y, b.right_bottom.x, b.right_bottom.y}}
  else
    out[n] = {player = true, type = "?", box = {-0.4, -0.4, 0.4, 0.4}}
  end
end
rcon.print(helpers.table_to_json(out))''').strip())
            cache.update(got)
            PROTOS.write_text(json.dumps(cache))
        except (OSError, ValueError, ConnectionError):
            pass  # offline: fall back on the type list below
    return cache


# --- the walk grid -------------------------------------------------------------------------

class Walk:
    """Where a worker can stand and what it can reach from the depots.

    Walk()                      what stands today
    Walk(plans="queued")        ...plus every queued plan as if built
    Walk(plans="all")           ...plus every plan file
    Walk(plans=[names], extra=[entities])   ...plus those plans and plan-style entities

    ok(x, y)        a worker standing at x,y gets there from the depots
    standable(x, y) ...and has a tile of free ground around it (a builder's standing spot)
    """

    def __init__(self, plans=None, extra=(), margin=16, files=None):
        files = files if files is not None else plan_files()
        if plans == "all":
            names = list(files)
        elif plans == "queued":
            names = [n for n in queued() if n in files]
        else:
            names = [n for n in (plans or []) if n in files]
        con = db()
        ours = con.execute("select min(x1), min(y1), max(x2), max(y2) from entity "
                           "where force = 'player' and type != 'character' and x > -150").fetchone()
        planned = [(e, n) for n in names for e in files[n]["entities"]] + [(e, "extra") for e in extra]
        xs = [ours[0], ours[2]] + [e["x"] for e, _ in planned] + [SPAWN[0]]
        ys = [ours[1], ours[3]] + [e["y"] for e, _ in planned] + [SPAWN[1]]
        self.x0, self.y0 = math.floor(min(xs)) - margin, math.floor(min(ys)) - margin
        x9, y9 = math.ceil(max(xs)) + margin, math.ceil(max(ys)) + margin
        self.w, self.h = (x9 - self.x0) * 2 + 1, (y9 - self.y0) * 2 + 1
        self.blocked = bytearray(self.w * self.h)
        self.owner = array("i", [-1]) * (self.w * self.h)
        self.things = []  # (name, x, y, owner): owner is "world", "wild", "water" or a plan name
        from . import world
        rows = world.overlapping(con, (self.x0, self.y0, x9, y9))   # through the x/y index
        water = con.execute("select x, y from water where x >= ? and x <= ? and y >= ? and y <= ?",
                            (self.x0 - 1, x9, self.y0 - 1, y9)).fetchall()
        con.close()
        info = protos({r[0] for r in rows} | {e["item"] for e, _ in planned})
        standing = set()
        for name, kind, x, y, x1, y1, x2, y2, force in rows:
            p = info.get(name)
            if (not p["player"]) if p else (kind in NO_COLLIDE_TYPES):
                continue
            standing.add((half(x), half(y)))
            self._block(x1, y1, x2, y2, (name, x, y, "world" if force == "player" else "wild"))
        water_id = len(self.things)
        self.things.append(("water", 0, 0, "water"))
        for x, y in water:
            self._block(x, y, x + 1, y + 1, None, water_id)
        for e, plan in planned:
            if (half(e["x"]), half(e["y"])) in standing:
                continue  # it stands (or something does on its spot): already in the grid
            p = info.get(e["item"])
            if p and not p["player"]:
                continue
            b = p["box"] if p else [-0.4, -0.4, 0.4, 0.4]
            if e.get("dir") in ("east", "west"):
                b = [b[1], b[0], b[3], b[2]]
            self._block(e["x"] + b[0], e["y"] + b[1], e["x"] + b[2], e["y"] + b[3], (e["item"], e["x"], e["y"], plan))
        self.reach = bytearray(self.w * self.h)
        sources = [SPAWN] + [tuple(d["stand"]) for d in json.loads(DEPOTS.read_text(encoding="utf-8"))]
        self._flood([n for n in (self._near_free(*s) for s in sources) if n is not None])

    # geometry
    def node(self, x, y):
        return round((x - self.x0) * 2), round((y - self.y0) * 2)

    def pos(self, i, j):
        return self.x0 + i / 2, self.y0 + j / 2

    def inside(self, i, j):
        return 0 <= i < self.w and 0 <= j < self.h

    def _block(self, x1, y1, x2, y2, thing, thing_id=None):
        if thing_id is None:
            thing_id = len(self.things)
            self.things.append(thing)
        i1 = max(0, math.ceil((x1 - HALF - self.x0) * 2 + 1e-6))
        i2 = min(self.w - 1, math.floor((x2 + HALF - self.x0) * 2 - 1e-6))
        j1 = max(0, math.ceil((y1 - HALF - self.y0) * 2 + 1e-6))
        j2 = min(self.h - 1, math.floor((y2 + HALF - self.y0) * 2 - 1e-6))
        for j in range(j1, j2 + 1):
            base = j * self.w
            for i in range(i1, i2 + 1):
                self.blocked[base + i] = 1
                self.owner[base + i] = thing_id

    def _near_free(self, x, y, r=4):
        i0, j0 = self.node(x, y)
        best = None
        for dj in range(-r, r + 1):
            for di in range(-r, r + 1):
                i, j = i0 + di, j0 + dj
                if self.inside(i, j) and not self.blocked[j * self.w + i]:
                    d = di * di + dj * dj
                    if best is None or d < best[0]:
                        best = (d, j * self.w + i)
        return best and best[1]

    def _flood(self, starts, mark=None):
        mark = self.reach if mark is None else mark
        w, size, blocked = self.w, self.w * self.h, self.blocked
        todo = deque()
        for n in starts:
            if not mark[n]:
                mark[n] = 1
                todo.append(n)
        seen = []
        while todo:
            n = todo.popleft()
            seen.append(n)
            i = n % w
            for m in (n - w, n + w, n - 1 if i else -1, n + 1 if i < w - 1 else -1):
                if 0 <= m < size and not blocked[m] and not mark[m]:
                    mark[m] = 1
                    todo.append(m)
        return seen

    # questions
    def free(self, x, y):
        i, j = self.node(x, y)
        return self.inside(i, j) and not self.blocked[j * self.w + i]

    def ok(self, x, y):
        i, j = self.node(x, y)
        return self.inside(i, j) and bool(self.reach[j * self.w + i])

    def _roomy(self, i, j):
        for dj in range(-CLEAR, CLEAR + 1):
            base = (j + dj) * self.w
            for di in range(-CLEAR, CLEAR + 1):
                if not self.inside(i + di, j + dj) or self.blocked[base + i + di]:
                    return False
        return True

    def standable(self, x, y):
        i, j = self.node(x, y)
        return self.inside(i, j) and bool(self.reach[j * self.w + i]) and self._roomy(i, j)

    def stand_for(self, x, y, reach=REACH):
        """A reachable standing spot within `reach` of x,y (the nearest), or None."""
        i0, j0 = self.node(x, y)
        r = int(reach * 2)
        best = None
        for dj in range(-r, r + 1):
            for di in range(-r, r + 1):
                d = di * di + dj * dj
                if d > r * r or (best and d >= best[0]):
                    continue
                i, j = i0 + di, j0 + dj
                if self.inside(i, j) and self.reach[j * self.w + i] and self._roomy(i, j):
                    best = (d, self.pos(i, j))
        return best and best[1]

    def pockets(self, least=4):
        """Free ground the depots cannot reach: [{x, y, tiles, box, room, walls, nodes}], the
        largest first. Pockets on the edge of the grid are the outside world and are left out.
        `room`: standing spots in it (a builder could be told to stand there); `walls`:
        Counter of (owner, name) of what encloses it."""
        w, h = self.w, self.h
        mark = bytearray(self.reach)
        out = []
        for n in range(w * h):
            if self.blocked[n] or mark[n]:
                continue
            nodes = self._flood([n], mark)
            if len(nodes) < least:
                continue
            edge = any(m % w in (0, w - 1) or m // w in (0, h - 1) for m in nodes)
            if edge:
                continue
            walls = set()
            for m in nodes:
                i = m % w
                for k in (m - w, m + w, m - 1 if i else -1, m + 1 if i < w - 1 else -1):
                    if 0 <= k < w * h and self.blocked[k]:
                        walls.add(self.owner[k])
            ps = [self.pos(m % w, m // w) for m in nodes]
            room = sum(1 for m in nodes if self._roomy(m % w, m // w))
            out.append({"x": sum(p[0] for p in ps) / len(ps), "y": sum(p[1] for p in ps) / len(ps),
                        "tiles": len(nodes) / 4, "room": room, "nodes": nodes,
                        "box": (min(p[0] for p in ps), min(p[1] for p in ps), max(p[0] for p in ps), max(p[1] for p in ps)),
                        "walls": Counter((self.things[t][3], self.things[t][0]) for t in walls)})
        return sorted(out, key=lambda p: -p["tiles"])

    def opening(self, pocket, depth=8):
        """The cheapest way out of a pocket: the fewest things to take away (or put under
        ground) to join it to the reachable ground. Returns [(name, x, y, owner)] or None."""
        w, size = self.w, self.w * self.h
        best = {}
        todo = deque()
        for n in pocket["nodes"]:
            best[n] = (0, None)
            todo.append((n, 0, frozenset()))
        found = None
        while todo:
            n, steps, through = todo.popleft()
            if found and len(through) >= len(found):
                continue
            i = n % w
            for m in (n - w, n + w, n - 1 if i else -1, n + 1 if i < w - 1 else -1):
                if not 0 <= m < size:
                    continue
                if self.reach[m]:
                    if found is None or len(through) < len(found):
                        found = through
                    continue
                if not self.blocked[m] or steps >= depth:
                    continue
                t = through | {self.owner[m]}
                if len(t) > 3 or self.things[self.owner[m]][3] in ("water",):
                    continue
                key = (m, t)
                if key in best:
                    continue
                best[key] = True
                todo.append((m, steps + 1, t))
        return None if found is None else [self.things[t] for t in found]


def plan_walk(name, walk=None, files=None):
    """Walkability of one plan once everything planned stands: entities no builder can reach
    a standing spot for, and the traps beside the plan (pockets with room to stand in that
    one of its entities helps to enclose)."""
    files = files or plan_files()
    walk = walk or Walk(plans="all", files=files)
    con = db()
    standing = {(half(x), half(y)) for x, y in con.execute("select x, y from entity where force = 'player'")}
    con.close()
    # What stands needs no builder; the rest needs a roomy spot (1.25 tiles clear: a little
    # stricter than build.stands) that can be walked to.
    stuck = [e for e in files[name]["entities"] if (half(e["x"]), half(e["y"])) not in standing
             and walk.stand_for(e["x"], e["y"]) is None]
    traps = [p for p in walk.pockets() if p["room"] and any(owner == name for owner, _ in p["walls"])]
    return stuck, traps


# --- where workers got stuck ---------------------------------------------------------------

STOP = re.compile(r"^(\S+) (\S+) (?:has nothing to do \(stopped: |stopped \()(.+?)\)")
BUILD = re.compile(r"^(\S+) build (\S+): (\d+) builders")
CANNOT = re.compile(r"cannot place (\S+) at (-?[\d.]+),(-?[\d.]+) \((.*)\)")
STUCK_WORDS = ("walk: blocked", "blocked at", "cannot place", "too far", "no free spot")


def stuck_log():
    """Stuck events from the director's log: [{what, where, plan, count, first, last}]."""
    events = {}
    plan = "?"
    try:
        lines = LOG.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for line in lines:
        m = BUILD.match(line)
        if m:
            plan = m.group(2)
            continue
        m = STOP.match(line)
        when = line[:8]
        if m and any(s in m.group(3) for s in STUCK_WORDS):
            what = m.group(3)
            at = re.search(r"blocked at (-?[\d.]+),(-?[\d.]+)", what)
            key = (what, plan if not at else "")
            ev = events.setdefault(key, {"what": what, "plan": plan, "who": set(), "count": 0, "first": when,
                                         "where": (float(at.group(1)), float(at.group(2))) if at else None})
            ev["count"] += 1
            ev["last"] = when
            ev["who"].add(m.group(2))
            continue
        m = CANNOT.search(line)
        if m:
            key = ("cannot place " + m.group(1) + ": " + m.group(4), m.group(2) + "," + m.group(3))
            ev = events.setdefault(key, {"what": key[0], "plan": plan, "who": set(), "count": 0, "first": when,
                                         "where": (float(m.group(2)), float(m.group(3)))})
            ev["count"] += 1
            ev["last"] = when
    return sorted(events.values(), key=lambda e: -e["count"])


def stuck_now():
    from . import crew
    try:
        status = crew.status()
    except Exception:
        return []
    return [(n, w["x"], w["y"], w["error"]) for n, w in status.items()
            if w.get("error") and any(s in w["error"] for s in STUCK_WORDS)]


# --- orphans -------------------------------------------------------------------------------

DETAIL = r'''
local P = helpers.json_to_table([==[
%s]==])
local s, f = game.surfaces[1], game.forces.player
local names = {}
for k, v in pairs(defines.entity_status) do names[v] = k end
local function at(e) return {e.name, e.position.x, e.position.y} end
local belts = {["transport-belt"] = true, ["underground-belt"] = true, ["splitter"] = true}
local out = {}
for i, q in ipairs(P) do
  local e = s.find_entities_filtered{name = q[1], position = {q[2], q[3]}, radius = 0.3, force = f, limit = 1}[1]
  local r = {ok = e ~= nil}
  if e then
    r.by = e.last_user and e.last_user.name or ""
    r.status = names[e.status] or ""
    r.minable = e.minable
    r.links, r.items = {}, 0
    local t = e.type
    if t == "inserter" then
      if e.pickup_target then table.insert(r.links, at(e.pickup_target)) end
      if e.drop_target then table.insert(r.links, at(e.drop_target)) end
      r.items = e.held_stack.valid_for_read and e.held_stack.count or 0
    elseif belts[t] then
      for _, side in pairs({"inputs", "outputs"}) do
        for _, n in pairs(e.belt_neighbours[side]) do table.insert(r.links, at(n)) end
      end
      for li = 1, e.get_max_transport_line_index() do r.items = r.items + #e.get_transport_line(li) end
    elseif t == "electric-pole" then
      local c = e.get_wire_connector(defines.wire_connector_id.pole_copper, false)
      r.wires = c and c.connection_count or 0
      local d = e.prototype.get_supply_area_distance()
      local p = e.position
      r.fed = s.count_entities_filtered{force = f, type = P.consumers,
        area = {{p.x - d, p.y - d}, {p.x + d, p.y + d}}}
    else
      local ok, n = pcall(function() return e.get_item_count() end)
      r.items = ok and n or 0
      local b = e.bounding_box
      for _, ins in pairs(s.find_entities_filtered{type = "inserter", force = f,
          area = {{b.left_top.x - 3, b.left_top.y - 3}, {b.right_bottom.x + 3, b.right_bottom.y + 3}}}) do
        if ins.pickup_target == e or ins.drop_target == e then table.insert(r.links, at(ins)) end
      end
    end
  end
  out[i] = r
end
rcon.print(helpers.table_to_json(out))
'''
WORKING = {"working", "normal", "low_power", "waiting_for_space_in_destination", "full_output"}


def orphans(files=None):
    """Everything of ours that stands on no plan's spot, each with a verdict:
    [{name, x, y, by, status, verdict, why}]; verdict is "scrap" or "keep"."""
    files = files or plan_files()
    spots = owned_spots(files)
    chests = config_chests()
    con = db()
    rows = [(n, t, x, y) for n, t, x, y in con.execute(
        "select name, type, x, y from entity where force = 'player' and type != 'character' and x > -150")
        if (half(x), half(y)) not in spots]
    con.close()
    if not rows:
        return []
    out = []
    for i in range(0, len(rows), 80):  # each lookup is one position: short calls
        part = rows[i:i + 80]
        payload = json.dumps([[n, x, y] for n, _, x, y in part])
        # the consumers list rides along as a field of the array's table
        code = (DETAIL % payload).replace("P.consumers", json.dumps(CONSUMERS).replace("[", "{").replace("]", "}"))
        got = json.loads(rcon.lua(code).strip())
        for (n, t, x, y), r in zip(part, got):
            if r.get("ok"):
                out.append({"name": n, "type": t, "x": x, "y": y, "by": r.get("by", ""), "status": r.get("status", ""),
                            "minable": r.get("minable", True), "items": r.get("items", 0), "wires": r.get("wires"),
                            "fed": r.get("fed"), "links": [tuple(q) for q in _list(r.get("links"))]})
    index = {(half(o["x"]), half(o["y"])): o for o in out}
    for o in out:
        key = (half(o["x"]), half(o["y"]))
        human = o["by"] and o["by"] != STREAMER
        owned_links = [q for q in o["links"] if (half(q[1]), half(q[2])) in spots or (half(q[1]), half(q[2])) in chests]
        o["verdict"], o["why"] = "scrap", "nothing uses it"
        if key in chests:
            o["verdict"], o["why"] = "keep", chests[key] + f", holds {o['items']} items"
        elif o["name"] in DEFENCES:
            o["verdict"], o["why"] = "keep", "defence in no plan (bin/perimeter decides)"
        elif not o["minable"] or o["name"].startswith("crash-site"):
            o["verdict"], o["why"] = "keep", "the crashed ship (landmark)"
        elif o["type"] == "electric-pole":
            if o["fed"]:
                o["verdict"], o["why"] = "keep", f"powers {o['fed']} machines"
            elif (o["wires"] or 0) >= 2:
                o["verdict"], o["why"] = "keep", f"joins {o['wires']} poles (taking it could cut a line)"
            else:
                o["why"] = f"loose pole: powers nothing, {o['wires'] or 0} wire"
        elif owned_links:
            q = owned_links[0]
            o["verdict"], o["why"] = "keep", f"connected to {q[0]} at ({q[1]:g},{q[2]:g}), status {o['status']}"
        elif o["status"] == "working":
            o["verdict"], o["why"] = "keep", "working"
        o["human"] = bool(human)
    # An orphan joined to an orphan that is kept for being in use is in use too.
    changed = True
    while changed:
        changed = False
        for o in out:
            if o["verdict"] == "scrap" and o["type"] != "electric-pole":
                for q in o["links"]:
                    other = index.get((half(q[1]), half(q[2])))
                    if other and other["verdict"] == "keep" and other["type"] != "electric-pole" \
                            and other["name"] not in DEFENCES:
                        o["verdict"], o["why"] = "keep", f"connected to {other['name']} at ({other['x']:g},{other['y']:g})"
                        changed = True
                        break
    for o in out:
        if o["human"] and o["verdict"] == "scrap":
            o["verdict"], o["why"] = "keep", "placed by a human player (" + o["why"] + "): reported, not touched"
        elif o["human"]:
            o["why"] += "; placed by a human player"
    return sorted(out, key=lambda o: (o["verdict"], o["name"], o["x"], o["y"]))


# --- trees and rocks in the walkways, litter, remnants --------------------------------------

def walkway_wild(files=None, wrecks=False):
    """Trees within WALKWAY tiles and rocks within ROCKS tiles of something of ours that
    stands: [(name, x, y)]. With `wrecks`: the crash-site wreckage (neutral) that close
    instead: workers snag on it in the iron field (the ship itself is ours and stays)."""
    con = db()
    ours = con.execute("select x1, y1, x2, y2 from entity where force = 'player' and type != 'character' "
                       "and x > -150").fetchall()
    far = max(WALKWAY, ROCKS)
    cells = {}
    for b in ours:
        for cx in range(math.floor((b[0] - far) / 8), math.floor((b[2] + far) / 8) + 1):
            for cy in range(math.floor((b[1] - far) / 8), math.floor((b[3] + far) / 8) + 1):
                cells.setdefault((cx, cy), []).append(b)
    out = []
    if not ours:
        con.close()
        return out
    from . import world
    near = (min(b[0] for b in ours) - far, min(b[1] for b in ours) - far,
            max(b[2] for b in ours) + far, max(b[3] for b in ours) + far)
    # Only what stands in the box of ours (plus `far`), through the x/y index: all 130 000 trees
    # of the map took 190 ms to read.
    for name, kind, x, y, x1, y1, x2, y2 in world.overlapping(
            con, near, "name, type, x, y, x1, y1, x2, y2",
            "force != 'player' and (type in ('tree', 'simple-entity') or name like 'crash-site%')"):
        wreck = name.startswith("crash-site")
        if wreck != wrecks:
            continue
        limit = WALKWAY if kind == "tree" else ROCKS
        for b in cells.get((math.floor(x / 8), math.floor(y / 8)), ()):
            dx = max(b[0] - x2, 0, x1 - b[2])
            dy = max(b[1] - y2, 0, y1 - b[3])
            if math.hypot(dx, dy) <= limit:
                out.append((name, x, y))
                break
    con.close()
    return out


def remnants(boxes):
    """Corpses and remnants per base box (counted, never touched: they fade by themselves)."""
    total = 0
    for i in range(0, len(boxes), 12):
        total += int(rcon.lua(r'''
local n = 0
for _, b in ipairs(helpers.json_to_table("''' + json.dumps(boxes[i:i + 12]) + r'''")) do
  n = n + game.surfaces[1].count_entities_filtered{type = "corpse", area = {{b[1], b[2]}, {b[3], b[4]}}}
end
rcon.print(n)''').strip() or 0)
    return total


# --- survey and run ------------------------------------------------------------------------

def describe_pocket(walk, p, owners=True):
    walls = ", ".join(f"{n} {name}" + (f" [{owner}]" if owners and owner not in ("world", "wild") else
                                         " (tree/rock)" if owner == "wild" else "")
                      for (owner, name), n in p["walls"].most_common(5))
    line = (f"  pocket at ({p['x']:.1f},{p['y']:.1f}) {p['tiles']:.1f} tiles, box {p['box'][0]:g},{p['box'][1]:g}.."
            f"{p['box'][2]:g},{p['box'][3]:g}, {'ROOM TO STAND' if p['room'] else 'too tight to stand in'}; walls: {walls}")
    way = walk.opening(p)
    if way:
        line += "\n      opening: " + " + ".join(f"{t[0]} at ({t[1]:g},{t[2]:g})" + (f" [{t[3]}]" if t[3] != "world" else "")
                                                 for t in way)
    return line


def built_pockets(walk):
    """Pockets that our buildings (or plans) help to enclose; forests and lakes alone do not count."""
    return [p for p in walk.pockets() if any(owner not in ("wild", "water") for owner, _ in p["walls"])]


def survey(verbose=True):
    from . import build
    files = plan_files()
    report = {}
    say = print if verbose else (lambda *a, **k: None)

    events = stuck_log()
    say(f"== stuck workers (director.log): {sum(e['count'] for e in events)} events in {len(events)} places")
    for e in events:
        where = f"at ({e['where'][0]:g},{e['where'][1]:g})" if e["where"] else f"while building {e['plan']}"
        say(f"  {e['count']:3}x {e['what']} {where} [{e['first']}..{e['last']}]")
    for n, x, y, err in stuck_now():
        say(f"  now: {n} at ({x:.0f},{y:.0f}): {err}")
    report["stuck"] = events

    found = orphans(files)
    report["orphans"] = found
    scrap = [o for o in found if o["verdict"] == "scrap"]
    say(f"== orphans (ours, on no plan's spot): {len(found)}; {len(scrap)} to scrap")
    for o in found:
        say(f"  {o['verdict']:5} {o['name']:22} ({o['x']:g},{o['y']:g})  {o['why']}")

    boxes = build.base_boxes()
    spots = build.litter(boxes)
    report["litter"] = spots
    say(f"== items on the ground: {sum(spots.values())} in {len(spots)} places"
        + (": " + ", ".join(f"{n} near ({cx * 8 + 4},{cy * 8 + 4})" for (cx, cy), n in sorted(spots.items())[:30]) if spots else ""))
    report["remnants"] = remnants(boxes)
    say(f"== corpses and remnants: {report['remnants']} (they fade; not touched)")

    wild = walkway_wild(files)
    report["wild"] = wild
    kinds = Counter("rock" if "rock" in n else "tree" for n, _, _ in wild)
    say(f"== in the walkways: {kinds['tree']} trees within {WALKWAY:g} tiles of our buildings, "
        f"{kinds['rock']} rocks within {ROCKS:g}")
    wrecks = walkway_wild(files, wrecks=True)
    report["wrecks"] = wrecks
    say(f"== crash-site wreckage within {ROCKS:g} tiles of our buildings: {len(wrecks)} (workers snag on it; "
        "kept until crew.lua can clear it: docs/tidy.md)")
    for n, x, y in wrecks:
        say(f"  {n} at ({x:g},{y:g})")

    walk = Walk(files=files)
    pockets = built_pockets(walk)
    report["pockets"] = pockets
    roomy = [p for p in pockets if p["room"]]
    say(f"== enclosed pockets today: {len(pockets)}, {len(roomy)} with room to stand in")
    for p in roomy + [p for p in pockets if not p["room"]][:10]:
        say(describe_pocket(walk, p))
    final = Walk(plans="queued", files=files)
    later = [p for p in built_pockets(final) if p["room"]
             and not any(abs(p["x"] - q["x"]) < 1 and abs(p["y"] - q["y"]) < 1 for q in roomy)]
    report["pockets_queued"] = later
    say(f"== pockets with room that the queued plans will close: {len(later)}")
    for p in later:
        say(describe_pocket(final, p))
    return report


def run(dry=True, wrecks=False):
    """Fix what is safe: ground items, walkway trees and rocks, orphans that nothing uses.
    `wrecks` also clears the crash-site wreckage in the walkways (needs the `fell` patch for
    lua/modules/crew.lua in docs/tidy.md; without it the helper skips them)."""
    from . import build
    report = survey(verbose=dry)
    scrap = [o for o in report["orphans"] if o["verdict"] == "scrap"]
    cells = sorted(report["litter"])
    wild = report["wild"] + (report["wrecks"] if wrecks else [])
    print(f"\nrun: pick up {sum(report['litter'].values())} ground items in {len(cells)} places; "
          f"fell {len(wild)} trees and rocks; scrap {len(scrap)} orphans:")
    for o in scrap:
        print(f"  scrap {o['name']:22} ({o['x']:g},{o['y']:g})  {o['why']}")
    kept = [o for o in report["orphans"] if o["verdict"] == "keep" and o.get("human")]
    for o in kept:
        print(f"  kept  {o['name']:22} ({o['x']:g},{o['y']:g})  {o['why']}")
    if dry:
        print("dry run: nothing done")
        return []
    jobs = []
    protected = build.protected()
    cmds = []
    for o in scrap:
        if (half(o["x"]), half(o["y"])) in protected:
            continue  # a plan or a depot claimed the spot since the survey
        cmds.append({"type": "walk", "x": o["x"], "y": o["y"], "radius": 4})
        cmds.append({"type": "unbuild", "x": o["x"], "y": o["y"], "name": o["name"]})
        cmds.append({"type": "pickup", "x": o["x"], "y": o["y"], "radius": 2})
    at = SPAWN
    rest = [(cx * 8 + 4, cy * 8 + 4) for cx, cy in cells]
    while rest:
        rest.sort(key=lambda c: math.dist(at, c))
        at = rest.pop(0)
        cmds.append({"type": "walk", "x": at[0], "y": at[1], "radius": 3})
        cmds.append({"type": "pickup", "x": at[0], "y": at[1], "radius": 8})
    if cmds:
        jobs.append((None, None, cmds))
    if wild:
        cmds, at, rest = [], SPAWN, [(x, y) for _, x, y in wild]
        while rest:
            rest.sort(key=lambda c: math.dist(at, c))
            at = rest.pop(0)
            cmds.append({"type": "walk", "x": at[0], "y": at[1], "radius": 3})
            cmds.append({"type": "fell", "x": at[0], "y": at[1]})
        jobs.append((None, None, cmds))
    if not jobs:
        print("nothing to do")
        return []
    if build.helpers_free() < len(jobs):
        raise SystemExit(f"tidy: needs {len(jobs)} helpers and {build.helpers_free()} are free; try again later")
    names = build.start(jobs, build.HELPERS)
    print("helpers out: " + ", ".join(names) + " (the director has them hand everything in and leave)")
    return names


def check(samples=300):
    """Compare the walk grid with the game: can a character be placed at random spots near
    our buildings? Prints how often the two agree."""
    import random
    walk = Walk()
    con = db()
    ours = con.execute("select x, y from entity where force = 'player' and type != 'character' and x > -150").fetchall()
    con.close()
    rnd = random.Random(1)
    pts = []
    while len(pts) < samples:
        x, y = rnd.choice(ours)
        pts.append((round((x + rnd.uniform(-4, 4)) * 2) / 2, round((y + rnd.uniform(-4, 4)) * 2) / 2))
    got = json.loads(rcon.lua(r'''
local out = {}
for i, p in ipairs(helpers.json_to_table("''' + json.dumps(pts) + r'''")) do
  out[i] = game.surfaces[1].can_place_entity{name = "character", position = {p[1], p[2]}} and 1 or 0
end
rcon.print(helpers.table_to_json(out))''').strip())
    both = Counter((walk.free(x, y), bool(g)) for (x, y), g in zip(pts, got))
    print(f"{samples} spots: free in both {both[(True, True)]}, blocked in both {both[(False, False)]}, "
          f"grid blocked / game free {both[(False, True)]} (the grid is stricter by design), "
          f"grid free / game blocked {both[(True, False)]} (should be 0, or workers and items standing there)")
    for (x, y), g in zip(pts, got):
        if walk.free(x, y) and not g:
            print(f"  grid free, game blocked at ({x:g},{y:g})")


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    cmd = args[0] if args else ""
    if cmd == "survey":
        survey()
    elif cmd == "run":
        run(dry="--dry" in flags, wrecks="--wrecks" in flags)
    elif cmd == "stuck":
        for e in stuck_log():
            where = f"at ({e['where'][0]:g},{e['where'][1]:g})" if e["where"] else f"while building {e['plan']}"
            print(f"{e['count']:3}x {e['what']} {where} [{e['first']}..{e['last']}] {' '.join(sorted(e['who']))}")
        for n, x, y, err in stuck_now():
            print(f"now: {n} at ({x:.0f},{y:.0f}): {err}")
    elif cmd == "pockets":
        walk = Walk(plans="all" if "--all" in flags else "queued" if "--queued" in flags else None)
        for p in built_pockets(walk):
            print(describe_pocket(walk, p))
    elif cmd == "walk":
        files = plan_files()
        names = [a.split("/")[-1].removesuffix(".json") for a in args[1:]] or [n for n in queued() if n in files]
        walk = Walk(plans="all", files=files)
        bad = 0
        for name in names:
            if name not in files:
                print(f"{name}: no such plan")
                continue
            stuck, traps = plan_walk(name, walk, files)
            bad += bool(stuck or traps)
            print(f"{name}: {len(files[name]['entities'])} entities, {len(stuck)} unbuilt with no reachable standing spot, "
                  f"{len(traps)} traps")
            for e in stuck[:12]:
                print(f"  unreachable {e['item']} at ({e['x']:g},{e['y']:g})")
            for p in traps:
                print(describe_pocket(walk, p))
        sys.exit(1 if bad else 0)
    elif cmd == "check":
        check()
    else:
        sys.exit(__doc__)
