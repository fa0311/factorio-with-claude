"""Explore: hundreds of unarmed scouts chart the map outward, frontier by frontier, to find ore.

  bin/explore run [--fresh] [--max N] [--reach TILES] [--iron N]
                          the supervisor (foreground; lives in the tmux window `explore`).
                          Resumes from runtime/explore.json unless --fresh.
  bin/explore start ...   open the tmux window `explore` running `bin/explore run ...`
  bin/explore status      alive, lost, UPS, chunks charted, chunks/min, frontier, patches per resource
  bin/explore patches [RES]  patch tables per resource (size, place, distance, nearest nest and grave)
  bin/explore danger      kill zones (clusters of graves) and the nests the scouts have seen
  bin/explore stop        end the supervisor and dismiss the scouts where they stand

How it works (docs/explore.md): the map is a grid of chunks. The frontier is every uncharted chunk
next to a charted one. Each scout is sent to the nearest frontier chunk that nobody has claimed,
that lies no closer to the base than the scout itself (scouts only move outward), and that an A*
over the chunk grid can reach without entering a danger zone (100+ tiles around every nest seen
and every grave) or a chunk known to be lake. When its chunk gets charted it is given the next.
Scouts start at muster points beyond the turret ring, never flee (`brave`) and never come home:
one that has nothing left to do is dismissed where it stands. A governor measures the server
(UPS over 20 s, RCON round trip, chunks waiting to be generated) and doubles the number of
scouts while it is healthy, halves it when it is not.

Files: runtime/explore.json (state, resumed after a restart), runtime/explore-danger.json
(nests, graves and kill zones for other tools: agent/assault.py, agent/arsenal.py).
"""
import heapq
import json
import math
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import crew, rcon

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "runtime" / "explore.json"
DANGER = ROOT / "runtime" / "explore-danger.json"
LOG = ROOT / "runtime" / "logs" / "explore.log"
DIRECTOR_LOG = ROOT / "runtime" / "logs" / "director.log"
BASE = (0.0, -60.0)

CH = 32
PASS = 4.0                 # seconds between passes
WINDOW = 20.0              # seconds of one health measurement
UPS_GOOD, UPS_BAD = 59.0, 57.0
RT_GOOD, RT_BAD = 0.15, 0.30
CAP_START, CAP_MIN = 64, 16
CAP_MAX = 2048             # scouts alive at once (--max); the governor is the real limit
STANDING = 128             # alive once the goal is met
REACH = 4000               # tiles from the base (grows by half when the frontier inside is used up)
MUSTER = 620.0             # muster points on a circle this far from the base, beyond the turret ring
MUSTER_POINTS = 16
NEST_R = 116.0             # danger radius around a nest chunk (100 + the nest's own size)
NEST_R_MIN = NEST_R        # never closer: routes keep 100+ tiles from every nest (user rule); no squeezing
STALL = 120                # seconds without an open frontier chunk before that happens
GRAVE_R = 100.0            # danger radius around a first grave; x1.5 for every further grave near it
GRAVE_R_MAX = 400.0
GRAVE_NEAR = 150.0
SPACING = 1                # chunks between two claimed frontier chunks (a scout charts 3x3)
LEGS = 14                  # walk orders given at once
ROUND = 300                # seconds between map scans + atlas rebuilds
SCAN_PACE, SCAN_PACE_MAX = 3.0, 24.0   # map scan: pause after each block = pace x the block's time
WATER_WALL = 720           # water tiles (of 1024) that make a chunk impassable

# Scouts carry Japanese given names like every worker (never numbers or role labels).
A = ["あや", "ゆう", "みさ", "まり", "さち", "ちか", "なな", "りさ", "えり", "かな", "のり", "ひな", "まい", "ゆり", "さや", "みな",
     "あい", "れい", "ゆき", "まき", "とも", "ふみ", "よし", "はる", "あき", "みほ"]
B = ["こ", "か", "な", "の", "え", "み", "ほ", "よ", "ね", "は", "さ", "せ", "り", "ゆ", "き", "お", "と", "る", "い", "ず",
     "ら", "め", "あ", "つ", "わ", "ろ", "も", "や", "ま", "れ", "ひ", "ふ", "て", "そ", "け", "ぬ", "む", "ち", "す", "く"]


def pool():
    """Given names for scouts that no other tool uses (about a thousand; a lost scout's name is free again)."""
    taken = set()
    for module, fields in (("build", ("NAMES", "HELPERS")), ("quartermaster", ("HAULERS",)),
                           ("assault", ("NAMES", "WAVE_NAMES"))):
        try:
            m = __import__(f"agent.{module}", fromlist=["x"])
            for f in fields:
                taken |= set(getattr(m, f, ()))
        except Exception as problem:  # another tool is being edited: its names are unknown for now
            log(f"names: agent.{module} does not load ({type(problem).__name__}); its names are not excluded")
    try:
        from . import gang
        taken |= {a + b for a in gang.A for b in gang.B}
    except Exception as problem:
        log(f"names: agent.gang does not load ({type(problem).__name__}); its names are not excluded")
    return [a + b for b in B for a in A if a + b not in taken]


def names(count):
    """Kept for other tools: `count` scout names."""
    return pool()[:count]


def log(text):
    line = time.strftime("%H:%M:%S ") + text
    if os.environ.get("EXPLORE_STDOUT"):
        print(line, flush=True)   # the tmux window tees it into the log
        return
    try:
        with LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


# --- the grid (pure) -------------------------------------------------------------------------

def cell_of(p):
    return (math.floor(p[0] / CH), math.floor(p[1] / CH))


def centre(c):
    return (c[0] * CH + 16.0, c[1] * CH + 16.0)


def octant(c, p):
    """Which of eight sides of chunk `c` the point `p` (tiles) lies on: 0..7."""
    x, y = centre(c)
    return int(((math.atan2(p[1] - y, p[0] - x) + math.pi) / (math.pi / 4) + 0.5)) % 8


N4 = ((1, 0), (-1, 0), (0, 1), (0, -1))
N8 = N4 + ((1, 1), (1, -1), (-1, 1), (-1, -1))


class Field:
    """What the supervisor knows of the map, in chunks."""

    def __init__(self, reach=REACH, base=BASE):
        self.reach, self.base = reach, base
        self.charted = set()
        self.frontier = set()
        self.walls = set()        # chunks no walk gets into (lake, cliffs): learned from "no path" and from water
        self.dead = set()         # frontier chunks given up (unreachable from every side tried)
        self.fails = {}           # frontier chunk -> failed tries
        self.sides = {}           # frontier chunk -> octants it could not be reached from ("no path")
        self.dangers = {}         # key -> (x, y, radius, kind)
        self.blocked = set()      # chunks inside a danger zone
        self.nest_r = NEST_R

    def fail_side(self, goal, here):
        """A walk to `goal` from `here` (tiles) answered "no path": the goal is unreachable from that
        side (a lake, cliffs). Given up when three sides failed."""
        sides = self.sides.setdefault(goal, set())
        sides.add(octant(goal, here))
        if len(sides) >= 3:
            self.dead.add(goal)

    def walled_from(self, goal, here):
        return octant(goal, here) in self.sides.get(goal, ())

    def inside(self, c):
        return math.dist(centre(c), self.base) <= self.reach

    def add_charted(self, cells):
        new = [c for c in cells if c not in self.charted]
        self.charted.update(new)
        for c in new:
            self.frontier.discard(c)
        for c in new:
            for dx, dy in N4:
                n = (c[0] + dx, c[1] + dy)
                if n not in self.charted and self.inside(n):
                    self.frontier.add(n)
        return len(new)

    def set_reach(self, reach):
        self.reach = reach
        self.frontier = set()
        for c in self.charted:
            for dx, dy in N4:
                n = (c[0] + dx, c[1] + dy)
                if n not in self.charted and self.inside(n):
                    self.frontier.add(n)

    def add_danger(self, key, x, y, radius, kind):
        old = self.dangers.get(key)
        if old and old[2] >= radius:
            return False
        self.dangers[key] = (x, y, radius, kind)
        self._block(x, y, radius)
        return True

    def _block(self, x, y, radius):
        k = int(radius // CH) + 2
        cx, cy = cell_of((x, y))
        for i in range(cx - k, cx + k + 1):
            for j in range(cy - k, cy + k + 1):
                if math.dist(centre((i, j)), (x, y)) <= radius:
                    self.blocked.add((i, j))

    def set_nest_radius(self, radius):
        for key, (x, y, _, kind) in list(self.dangers.items()):
            if kind == "nest":
                self.dangers[key] = (x, y, radius, kind)
        self.reblock()

    def reblock(self):
        self.blocked = set()
        for x, y, radius, _ in self.dangers.values():
            self._block(x, y, radius)

    def open(self):
        """Frontier chunks a scout may still be sent to."""
        return [c for c in self.frontier if c not in self.blocked and c not in self.dead]

    def open_out(self, floor):
        return sum(1 for c in self.open() if math.dist(centre(c), self.base) >= floor)

    def escape(self, start, limit=600):
        """Chunks from `start` inside a danger zone to the nearest chunk outside, stepping away from
        the danger points rather than past them. [start] when it is not in danger; None if walled in."""
        if start not in self.blocked:
            return [start]
        here = centre(start)
        near = [d for d in self.dangers.values() if math.dist(d[:2], here) <= d[2] + 200]

        def depth(c):   # how deep in danger a chunk lies: 0 at the rim
            p = centre(c)
            return max((d[2] - math.dist(d[:2], p) for d in near), default=0.0)
        best, prev, heap, seen = {start: 0.0}, {}, [(0.0, start)], 0
        while heap and seen < limit:
            cost, c = heapq.heappop(heap)
            if c not in self.blocked:
                path = [c]
                while c != start:
                    c = prev[c]
                    path.append(c)
                return path[::-1]
            if cost > best[c]:
                continue
            seen += 1
            for dx, dy in N8:
                n = (c[0] + dx, c[1] + dy)
                if n in self.walls:
                    continue
                g = cost + 1.0 + max(0.0, depth(n) - depth(c)) / 8.0   # going deeper costs dearly
                if g < best.get(n, math.inf):
                    best[n], prev[n] = g, c
                    heapq.heappush(heap, (g, n))
        return None

    def route(self, start, goal, limit=None):
        """A* over chunks from `start` to `goal`: never through a danger zone or a wall. A start
        inside a danger zone first takes the way out (escape). None when there is no route."""
        if start == goal:
            return [start]
        if goal in self.blocked or goal in self.walls:
            return None
        if start in self.blocked:
            out = self.escape(start)
            rest = out and self.route(out[-1], goal, limit)
            return out[:-1] + rest if rest else None
        limit = limit or int(2000 + 200 * math.dist(start, goal))
        best, prev, heap, seen = {start: 0.0}, {}, [(math.dist(start, goal), 0.0, start)], 0
        while heap:
            _, cost, c = heapq.heappop(heap)
            if c == goal:
                path = [c]
                while c != start:
                    c = prev[c]
                    path.append(c)
                return path[::-1]
            if cost > best[c]:
                continue
            seen += 1
            if seen > limit:
                return None
            for dx, dy in N8:
                n = (c[0] + dx, c[1] + dy)
                if n in self.blocked or n in self.walls:
                    continue
                if dx and dy and ((c[0] + dx, c[1]) in self.walls or (c[0], c[1] + dy) in self.walls):
                    continue  # no cutting the corner of a lake
                g = cost + (1.4142 if dx and dy else 1.0)
                if g < best.get(n, math.inf):
                    best[n], prev[n] = g, c
                    heapq.heappush(heap, (g + math.dist(n, goal), g, n))
        return None


def grave_radius(point, graves):
    """Danger radius of a new grave: 100, and half as much again for every earlier grave near it."""
    near = sum(1 for g in graves if math.dist(g[:2], point) <= GRAVE_NEAR)
    return min(GRAVE_R * 1.5 ** near, GRAVE_R_MAX)


def blocking(field, nests, top=20):
    """The nests whose danger zone covers the most frontier chunks: [{x, y, frontier}] (assault targets
    that open the map)."""
    shut = [c for c in field.frontier if c in field.blocked and c not in field.dead]
    out = []
    for n in nests.values():
        k = sum(1 for c in shut if math.dist(centre(c), (n["x"], n["y"])) <= field.nest_r)
        if k:
            out.append({"x": n["x"], "y": n["y"], "frontier": k})
    return sorted(out, key=lambda b: -b["frontier"])[:top]


def kill_zones(graves):
    """Graves clustered (150 tiles): [{x, y, radius, deaths}] with the most deadly first."""
    zones = []
    for g in graves:
        z = next((z for z in zones if math.dist((z["x"], z["y"]), g[:2]) <= GRAVE_NEAR), None)
        if z:
            n = z["deaths"]
            z["x"], z["y"], z["deaths"] = (z["x"] * n + g[0]) / (n + 1), (z["y"] * n + g[1]) / (n + 1), n + 1
            z["radius"] = max(z["radius"], g[2] if len(g) > 2 else GRAVE_R)
        else:
            zones.append({"x": float(g[0]), "y": float(g[1]), "radius": g[2] if len(g) > 2 else GRAVE_R, "deaths": 1})
    for z in zones:
        z["x"], z["y"] = round(z["x"]), round(z["y"])
    return sorted(zones, key=lambda z: -z["deaths"])


def claim_zone(claims, spacing=SPACING):
    out = set()
    for cx, cy in claims:
        for i in range(-spacing, spacing + 1):
            for j in range(-spacing, spacing + 1):
                out.add((cx + i, cy + j))
    return out


def pick(field, here, taken, floor, tries=4, skip=()):
    """The nearest open frontier chunk to `here` (tiles) that is not in `taken` (claims and the
    chunks around them), lies at least `floor` tiles from the base (outward only) and has a
    route. Returns (chunk, route) or (None, None)."""
    start = cell_of(here)

    def ok(c):
        return (c not in field.blocked and c not in field.dead and c not in taken and c not in skip
                and math.dist(centre(c), field.base) >= floor and not field.walled_from(c, here))

    found = []
    for ring in (6, 16):
        found = [(start[0] + i, start[1] + j) for i in range(-ring, ring + 1) for j in range(-ring, ring + 1)
                 if (start[0] + i, start[1] + j) in field.frontier and ok((start[0] + i, start[1] + j))]
        if found:
            break
    if not found:
        found = [c for c in field.frontier if ok(c)]
    found.sort(key=lambda c: math.dist(c, start))
    for c in found[:tries]:
        path = field.route(start, c)
        if path:
            return c, path
        field.fails[c] = field.fails.get(c, 0) + 0.25   # no dry route four times over: given up
        if field.fails[c] >= 2:
            field.dead.add(c)
    return None, None


def walk_orders(path):
    """Crew orders for a chunk route: brave first (never flee), then walks from centre to centre."""
    out = [{"type": "brave"}]
    for c in path[1:LEGS + 1] or path:
        x, y = centre(c)
        out.append({"type": "walk", "x": x, "y": y, "radius": 6})
    return out


def muster_points(field, radius, count=MUSTER_POINTS):
    """Points on a circle around the base, pushed outward until they stand on charted, dry ground
    outside every danger zone."""
    out = []
    for i in range(count):
        a = 2 * math.pi * i / count
        for step in range(10):
            r = radius + 64 * step
            p = (field.base[0] + math.cos(a) * r, field.base[1] + math.sin(a) * r)
            c = cell_of(p)
            if c in field.charted and c not in field.blocked and c not in field.walls:
                out.append((round(p[0]), round(p[1])))
                break
    return out


class Governor:
    """How many scouts the server carries: doubled while it is healthy and the present number
    is really out there, halved when it is not."""

    def __init__(self, cap=CAP_START, top=CAP_MAX):
        self.cap, self.top = cap, top
        self.tick = self.at = None
        self.rts = []
        self.ups = 60.0
        self.rt = 0.0
        self.state = "start"
        self.scan_pace = SCAN_PACE

    def sample(self, tick, now, rt, alive, waiting=0, scanning=False):
        """One pass's measurement. Returns "grow", "throttle", "slow-scan" (the server was slow while
        our own map scan ran: the scan is slowed first, the scouts stay) or None."""
        self.rts.append(rt)
        if self.tick is None:
            self.tick, self.at = tick, now
            return None
        if now - self.at < WINDOW:
            return None
        self.ups = (tick - self.tick) / (now - self.at)
        self.rt = sorted(self.rts)[len(self.rts) // 2]
        self.tick, self.at, self.rts = tick, now, []
        if self.ups < UPS_BAD or self.rt > RT_BAD:
            if scanning and self.scan_pace < SCAN_PACE_MAX:
                self.scan_pace = min(SCAN_PACE_MAX, self.scan_pace * 2)
                self.state = "slow-scan"
                return "slow-scan"
            self.cap = max(CAP_MIN, min(self.cap, alive) // 2)
            self.state = "throttle"
            return "throttle"
        if self.ups >= UPS_GOOD and self.rt < RT_GOOD and waiting <= max(8, alive // 4):
            self.state = "healthy"
            self.scan_pace = max(SCAN_PACE, self.scan_pace / 1.5)
            if alive >= self.cap * 0.7 and self.cap < self.top:
                self.cap = min(self.top, self.cap * 2)
                return "grow"
            return None
        self.state = "hold"
        return None


# --- the game --------------------------------------------------------------------------------

POLL = r'''
local s, f = game.surfaces[1], game.forces.player
local q = helpers.json_to_table([==[
%s]==])
local out = {"t " .. game.tick}
local ws = storage.claude and storage.claude.crew and storage.claude.crew.workers or {}
for _, name in ipairs(q.names) do
  local w = ws[name]
  if w and w.entity and w.entity.valid then
    local p = w.entity.position
    out[#out + 1] = string.format("w %%s %%.0f %%.0f %%s %%d %%s", name, p.x, p.y, w.cmd and w.cmd.type or "-", #w.queue, w.error or "")
  end
end
-- Chunk flags from the frontier inward: only the chunks asked for and at most 3 steps beyond a
-- newly charted one, never more than 8000 flags. In each newly charted chunk (32x32 tiles) the
-- spawners and worms are counted.
local list, seen, head, n, waiting = {}, {}, 1, 0, 0
for i = 1, #q.frontier, 2 do list[#list + 1] = {q.frontier[i], q.frontier[i + 1], 0} end
while head <= #list and n < 8000 do
  local c = list[head]
  head = head + 1
  local k = (c[1] + 50000) * 100000 + c[2] + 50000
  if not seen[k] then
    seen[k] = true
    n = n + 1
    if f.is_chunk_charted(s, {c[1], c[2]}) then
      if not s.is_chunk_generated({c[1], c[2]}) then
        waiting = waiting + 1
      else
        out[#out + 1] = "c " .. c[1] .. " " .. c[2]
        if c[3] < 3 then
          list[#list + 1] = {c[1] + 1, c[2], c[3] + 1}
          list[#list + 1] = {c[1] - 1, c[2], c[3] + 1}
          list[#list + 1] = {c[1], c[2] + 1, c[3] + 1}
          list[#list + 1] = {c[1], c[2] - 1, c[3] + 1}
        end
        local e = s.find_entities_filtered{area = {{c[1] * 32, c[2] * 32}, {c[1] * 32 + 32, c[2] * 32 + 32}},
          force = "enemy", type = {"unit-spawner", "turret"}}
        if #e > 0 then
          local x, y, sp = 0, 0, 0
          for _, o in pairs(e) do
            x, y = x + o.position.x, y + o.position.y
            if o.type == "unit-spawner" then sp = sp + 1 end
          end
          out[#out + 1] = string.format("n %%d %%d %%.0f %%.0f %%d %%d", c[1], c[2], x / #e, y / #e, sp, #e - sp)
        end
      end
    end
  end
end
-- Known nest chunks to re-check (once a minute): those with no spawner or worm left are reported.
local cl = q.check or {}
for i = 1, #cl, 2 do
  local cx, cy = cl[i], cl[i + 1]
  if s.is_chunk_generated({cx, cy}) and s.count_entities_filtered{area = {{cx * 32, cy * 32}, {cx * 32 + 32, cy * 32 + 32}},
      force = "enemy", type = {"unit-spawner", "turret"}, limit = 1} == 0 then
    out[#out + 1] = "x " .. cx .. " " .. cy
  end
end
out[#out + 1] = "g " .. waiting
rcon.print(table.concat(out, "\n"))
'''

SEND = r'''
local q = helpers.json_to_table([==[
%s]==])
local n = 0
for _, o in ipairs(q) do
  local ok = true
  if o.spawn then ok = remote.call("claude", "call", "crew", "spawn", o.name, o.spawn[1], o.spawn[2]) == "ok" end
  if ok and remote.call("claude", "call", "crew", "order", o.name, o.cmds, true, false) == "ok" then n = n + 1 end
end
rcon.print(n)
'''


def parse_poll(text):
    """(tick, workers {name: {x, y, doing, queued, error}}, charted chunks, nests, waiting)"""
    tick, workers, cells, nests, waiting = 0, {}, [], [], 0
    for line in text.split("\n"):
        p = line.split(" ")
        if p[0] == "t":
            tick = int(p[1])
        elif p[0] == "w" and len(p) >= 6:
            workers[p[1]] = {"x": float(p[2]), "y": float(p[3]), "doing": "" if p[4] == "-" else p[4],
                             "queued": int(p[5]), "error": " ".join(p[6:]).strip()}
        elif p[0] == "c":
            cells.append((int(p[1]), int(p[2])))
        elif p[0] == "n":
            nests.append({"cell": (int(p[1]), int(p[2])), "x": float(p[3]), "y": float(p[4]),
                          "spawners": int(p[5]), "worms": int(p[6])})
        elif p[0] == "g":
            waiting = int(p[1])
    return tick, workers, cells, nests, waiting


def parse_cleared(text):
    """Nest chunks the poll found empty: [(cx, cy)]."""
    return [(int(p[1]), int(p[2])) for p in (line.split(" ") for line in text.split("\n")) if p[0] == "x" and len(p) == 3]


def poll(names_, frontier, check=()):
    flat = [v for c in frontier for v in c]
    started = time.time()
    text = rcon.lua(POLL % json.dumps({"names": list(names_), "frontier": flat, "check": [v for c in check for v in c]},
                                      ensure_ascii=False), timeout=30)
    return parse_poll(text), parse_cleared(text), time.time() - started


def send(batch):
    """[{name, spawn?: [x, y], cmds: [...]}] in RCON calls of about 20 kB."""
    done, part, size = 0, [], 0
    for o in batch + [None]:
        if o is not None:
            item = {"name": o["name"], "cmds": json.dumps(o["cmds"])}
            if o.get("spawn"):
                item["spawn"] = list(o["spawn"])
            part.append(item)
            size += len(item["cmds"]) + 80
        if part and (o is None or size > 20000):
            done += int(rcon.lua(SEND % json.dumps(part, ensure_ascii=False), timeout=30).strip() or 0)
            part, size = [], 0
    return done


# --- state -----------------------------------------------------------------------------------

def load_state():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save_state(state):
    tmp = STATE.with_name(f".{STATE.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STATE)


def new_state():
    return {"version": 2, "run": f"{time.time():.0f}", "started": time.time(), "scouts": {}, "graves": [],
            "nests": {}, "walls": [], "dead": [], "sent": 0, "lost": 0, "dismissed": 0, "muster": MUSTER,
            "history": [], "throttles": [], "announced": [], "observed": [], "now": {}}


def publish_danger(state):
    """runtime/explore-danger.json: what other tools (assault, arsenal) read."""
    graves = state["graves"]
    data = {"updated": int(time.time()),
            "about": "nests seen by scouts (chunk centroids), graves of scouts, kill zones (graves within 150 tiles)",
            "nests": sorted(state["nests"].values(), key=lambda n: math.dist((n["x"], n["y"]), BASE)),
            "kill_zones": kill_zones(graves),
            "graves": [{"x": g[0], "y": g[1], "radius": g[2], "at": g[3]} for g in graves],
            "blocking": state.get("blocking", [])}
    tmp = DANGER.with_name(f".{DANGER.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, DANGER)


# --- the map round (scan what is new, rebuild the atlas) -------------------------------------

def map_round(cells, result):
    """Thread: scan the chunks charted since the last round into world.db (bounded blocks, the same
    read bin/world scan uses), mark the map as scanned, rebuild the atlas without asking the game
    for the chunk list again, and read the patch table."""
    try:
        from . import atlas, world
        db = atlas.connect()
        now = int(time.time())
        with db:
            db.executemany("insert or ignore into charted values (?, ?, ?)", [(a, b, now) for a, b in cells])
        full = int(world.meta(db, "full_scanned") or 0)
        todo = [(a, b) for a, b, at in db.execute("select cx, cy, at from charted") if at > full]
        started = time.time()
        for b in world.charted_blocks(todo):
            t = time.time()
            world.scan_area(db, *b)
            # Paced by the governor: after each block the server gets `pace` times the block's own time.
            time.sleep(max(0.1, result.get("pace", SCAN_PACE) * (time.time() - t)))
        with db:
            db.execute("insert or replace into meta values ('full_scanned', ?)", (str(int(time.time())),))
        db.close()
        out = subprocess.run([str(ROOT / "bin" / "atlas"), "build", "--offline"], capture_output=True, text=True, timeout=900)
        db = atlas.connect()
        result["patches"] = atlas.rows(db, "ore") + atlas.rows(db, "oil")
        result["water"] = [(a, b) for a, b, n in db.execute(
            "select (x + 3200000) / 32 - 100000, (y + 3200000) / 32 - 100000, count(*) from water group by 1, 2") if n >= WATER_WALL]
        result["note"] = f"scanned {len(todo)} new chunks in {time.time() - started:.0f} s; " + " ".join((out.stdout or out.stderr).split())[-120:]
        db.close()
    except Exception as problem:
        result["error"] = f"{type(problem).__name__}: {problem}"
    result["done"] = True


def patch_tables(patches, graves=()):
    """{resource: rows (amount, centre, distance, bearing, nearest nest and grave), biggest first}."""
    out = {}
    for p in patches:
        grave = min((math.dist((p["cx"], p["cy"]), g[:2]) for g in graves), default=None)
        out.setdefault(p["name"], []).append({
            "amount": p["amount"], "x": round(p["cx"]), "y": round(p["cy"]), "dist": round(p["dist"]),
            "bearing": p["bearing"], "nest": None if p["nest_dist"] is None else round(p["nest_dist"]),
            "grave": None if grave is None else round(grave), "partial": bool(p.get("partial"))})
    for rows in out.values():
        rows.sort(key=lambda r: -r["amount"])
    return out


def patch_summary(patches, graves=(), min_amount=1_000_000):
    """Counts per resource, counts of 1M+, and the iron table rows."""
    counts, big = {}, {}
    for p in patches:
        counts[p["name"]] = counts.get(p["name"], 0) + 1
        if p["amount"] >= min_amount:
            big[p["name"]] = big.get(p["name"], 0) + 1
    return counts, big, patch_tables(patches, graves).get("iron-ore", [])


# What is announced on the stream when found: resource -> (smallest amount, spoken name).
ANNOUNCE = {"iron-ore": (1_000_000, "鉄鉱床"), "copper-ore": (1_000_000, "銅鉱床"), "uranium-ore": (100_000, "ウラン鉱床")}
BEARING_JA = {"N": "北", "S": "南", "E": "東", "W": "西"}


def bearing_ja(b):
    return "".join(BEARING_JA.get(ch, ch) for ch in b)


def new_finds(tables, announced):
    """Patches worth announcing that are not within about 100 tiles of one announced before.
    `announced` holds "resource:X:Y" (X, Y in hundreds of tiles; old entries [X, Y] are iron) and is
    extended in place. Returns [(resource, row)]."""
    seen = set()
    for a in announced:
        if isinstance(a, str):
            r, x, y = a.split(":")
            seen.add((r, int(x), int(y)))
        else:
            seen.add(("iron-ore", a[0], a[1]))
    out = []
    for res, (least, _) in ANNOUNCE.items():
        for row in tables.get(res, []):
            spot = (round(row["x"] / 100), round(row["y"] / 100))
            if row["amount"] < least or any(r == res and abs(spot[0] - x) <= 1 and abs(spot[1] - y) <= 1 for r, x, y in seen):
                continue
            seen.add((res, *spot))
            announced.append(f"{res}:{spot[0]}:{spot[1]}")
            out.append((res, row))
    return out


def goal_all(tables, want):
    """The exploring goal: `want` iron and `want` copper patches of 1M+ clear of nests, coal, and at least
    one uranium patch and one crude oil field clear of nests."""
    def clear(res, least):
        return sum(1 for r in tables.get(res, []) if r["amount"] >= least and (r["nest"] is None or r["nest"] >= 100))
    return (clear("iron-ore", 1_000_000) >= want and clear("copper-ore", 1_000_000) >= want
            and clear("coal", 1_000_000) >= max(1, want // 2) and clear("uranium-ore", 100_000) >= 1
            and clear("crude-oil", 0) >= 1)


def patch_line(res, rows):
    """'iron-ore 17 (15 of 1M+, 7 clear of nests, nearest 1M+ 453 tiles)'"""
    big = [r for r in rows if r["amount"] >= 1_000_000]
    clear = [r for r in big if r["nest"] is None or r["nest"] >= 100]
    near = min((r["dist"] for r in big), default=None)
    return f"{res} {len(rows)} ({len(big)} of 1M+, {len(clear)} clear of nests" + (f", nearest 1M+ {near} tiles)" if near else ")")


def goal_met(iron, want, min_amount=1_000_000, clear=100):
    """`want` iron patches of 1M+ whose nearest nest is at least `clear` tiles away (ore under a
    nest is not ours yet)."""
    return sum(1 for r in iron if r["amount"] >= min_amount and (r["nest"] is None or r["nest"] >= clear)) >= want


def provoked(state, now, lines):
    """Did the base lose buildings soon after scouts died near it? `lines` are director.log lines.
    Returns a sentence or None."""
    near = [g for g in state["graves"] if now - g[3] <= 600 and math.dist(g[:2], BASE) <= state["muster"] + 200]
    if len(near) < 3:
        return None
    lost = 0
    for line in lines:
        if "sentinel:" in line and "lost entities" in line:
            try:
                h, m, s = (int(v) for v in line[:8].split(":"))
                n = int(line.split("sentinel:")[1].split()[0])
            except (ValueError, IndexError):
                continue
            t = time.localtime(now)
            age = (t.tm_hour * 3600 + t.tm_min * 60 + t.tm_sec - h * 3600 - m * 60 - s) % 86400
            if age <= 600:
                lost += n
    if lost:
        return f"{len(near)} scouts died within {state['muster'] + 200:.0f} tiles of the base and the base lost {lost} buildings in the same 10 minutes"
    return None


def say(text):
    try:
        subprocess.Popen([str(ROOT / "bin" / "say"), text], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


# --- the supervisor --------------------------------------------------------------------------

def supervise(fresh=False, top=CAP_MAX, reach=REACH, want=10):
    from . import atlas
    state = None if fresh else load_state()
    if not state or state.get("version") != 2:
        old = state or {}
        state = new_state()
        state["graves"] = [[g[0], g[1], GRAVE_R, time.time()] for g in old.get("graves", [])]
    resumed = bool(state["scouts"])
    state["run"] = f"{time.time():.0f}"
    state.pop("stop", None)
    state["reach"] = max(reach, state.get("reach", 0))
    state["top"], state["want"] = top, want
    save_state(state)

    field = Field(state["reach"])
    field.nest_r = max(NEST_R_MIN, state.get("nest_r", NEST_R))
    state["nest_r"] = field.nest_r
    stalled = None
    db = atlas.connect()
    field.add_charted(atlas.charted(db) or atlas.fetch_charted(db))
    for n in atlas.nests(db):
        key = "%d:%d" % cell_of((n["x"], n["y"]))
        state["nests"].setdefault(key, {"x": round(n["x"]), "y": round(n["y"]), "spawners": n.get("spawners", 1),
                                        "worms": n.get("worms", 0), "seen": int(time.time()), "from": "atlas"})
    for x, y in db.execute("select x, y from entity where force = 'enemy' and type in ('unit-spawner', 'turret')"):
        key = "%d:%d" % cell_of((x, y))
        state["nests"].setdefault(key, {"x": round(x), "y": round(y), "spawners": 1, "worms": 0,
                                        "seen": int(time.time()), "from": "world.db"})
    patches = atlas.rows(db, "ore") + atlas.rows(db, "oil")
    water = [(a, b) for a, b, n in db.execute(
        "select (x + 3200000) / 32 - 100000, (y + 3200000) / 32 - 100000, count(*) from water group by 1, 2") if n >= WATER_WALL]
    db.close()
    field.walls = {tuple(c) for c in state["walls"]} | set(water)
    field.dead = {tuple(c) for c in state["dead"]}
    field.sides = {tuple(int(v) for v in k.split(":")): set(o) for k, o in state.get("sides", {}).items()}
    for key, n in state["nests"].items():
        field.add_danger("n" + key, n["x"], n["y"], field.nest_r, "nest")
    for i, g in enumerate(state["graves"]):
        field.add_danger(f"g{i}", g[0], g[1], g[2], "grave")

    mine = pool()
    gov = Governor(min(state.get("cap", CAP_START), top), top)
    dismissed = set()
    # Scouts of an earlier run that still walk: taken over (never doubled).
    for name in crew.status():
        if name in mine and name not in state["scouts"]:
            state["scouts"][name] = {"at": None, "goal": None}
    first = True
    last_check = 0.0
    standing = False
    round_at = time.time() + (60 if not resumed else 30)
    round_result = None
    minute = 0.0
    counts, big, iron = patch_summary(patches, state["graves"])
    tables = patch_tables(patches, state["graves"])
    log(f"explore: {'resumed' if resumed else 'started'}: {len(field.charted)} chunks charted, frontier {len(field.frontier)}, "
        f"{len(state['nests'])} nest chunks, {len(state['graves'])} graves, {len(state['scouts'])} scouts on the books, "
        f"iron patches of 1M+: {big.get('iron-ore', 0)}, cap {gov.cap}/{top}")

    while True:
        loop_at = time.time()
        disk = load_state()
        if disk and (disk.get("run") != state["run"] or disk.get("stop")):
            if disk.get("stop"):
                send([{"name": n, "cmds": [{"type": "leave", "force": True}]} for n in state["scouts"]])
                log(f"explore: stopped; {len(state['scouts'])} scouts dismissed where they stood")
            return
        now_check = time.time() - last_check >= 60
        try:
            check = [tuple(int(v) for v in k.split(":")) for k in state["nests"]][:2000] if now_check else []
            (tick, workers, cells, nests, waiting), cleared, _ = poll(state["scouts"], sorted(field.frontier), check)
            # Health probe: a one-line command answers within a tick or two when the server is well
            # (a long command like the poll above is answered about 0.15 s later whatever the load).
            probe = time.time()
            tick = int(rcon.lua("rcon.print(game.tick)").strip() or tick)
            rt = time.time() - probe
        except (OSError, ValueError) as problem:  # the server is away: keep the state, try again
            log(f"explore: no answer from the game ({type(problem).__name__}); waiting")
            gov.tick = None
            first = True
            time.sleep(15)
            continue
        now = time.time()
        fresh_cells = field.add_charted(cells)
        changed = False
        last_check = now if now_check else last_check
        if cleared:
            # Nests destroyed (bin/assault, turrets): their danger zones go; the graves stay.
            for c in cleared:
                state["nests"].pop("%d:%d" % c, None)
                field.dangers.pop("n%d:%d" % c, None)
            field.reblock()
            changed = True
            log(f"CLEARED: {len(cleared)} nest chunks have no spawner or worm left; their zones are open again")
        for n in nests:
            key = "%d:%d" % n["cell"]
            if key not in state["nests"]:
                state["nests"][key] = {"x": round(n["x"]), "y": round(n["y"]), "spawners": n["spawners"],
                                       "worms": n["worms"], "seen": int(now), "from": "scout"}
            changed |= field.add_danger("n" + key, n["x"], n["y"], field.nest_r, "nest")

        # The dead: missing without having been dismissed. After a restart nobody counts as dead.
        for name in [n for n in state["scouts"] if n not in workers]:
            s = state["scouts"].pop(name)
            if name in dismissed or first or not s.get("at"):
                dismissed.discard(name)
                continue
            state["lost"] += 1
            radius = grave_radius(s["at"], state["graves"])
            state["graves"].append([s["at"][0], s["at"][1], radius, int(now)])
            field.add_danger(f"g{len(state['graves']) - 1}", s["at"][0], s["at"][1], radius, "grave")
            changed = True
        first = False

        scanning = round_result is not None and not round_result.get("done")
        event = gov.sample(tick, now, rt, len(workers), waiting, scanning)
        if round_result is not None:
            round_result["pace"] = gov.scan_pace
        cap = min(gov.cap, STANDING) if standing else gov.cap
        if event == "throttle":
            state["throttles"].append([int(now), round(gov.ups, 1), round(gov.rt, 3), len(workers), gov.cap])
            log(f"THROTTLE: {gov.ups:.1f} UPS, RCON {gov.rt * 1000:.0f} ms with {len(workers)} scouts: cap {gov.cap}")
        elif event == "slow-scan":
            state["throttles"].append([int(now), round(gov.ups, 1), round(gov.rt, 3), len(workers), gov.cap])
            log(f"THROTTLE (map scan): {gov.ups:.1f} UPS, RCON {gov.rt * 1000:.0f} ms while scanning: scan pace {gov.scan_pace:.0f}x, scouts kept")
        elif event == "grow":
            log(f"healthy ({gov.ups:.1f} UPS, RCON {gov.rt * 1000:.0f} ms, {len(workers)} scouts): cap {gov.cap}")

        batch = []
        assigned = 0
        claims = {}
        for name, s in state["scouts"].items():
            if s.get("goal"):
                claims[tuple(s["goal"])] = name
        taken = claim_zone(claims)
        # Thin out when over the cap: the scouts furthest from their goal go first.
        over = len(workers) - cap
        if over > 0:
            def spare(name):
                s = state["scouts"][name]
                w = workers[name]
                return math.dist((w["x"], w["y"]), centre(tuple(s["goal"]))) if s.get("goal") else 1e9
            for name in sorted(workers, key=spare, reverse=True)[:over]:
                batch.append({"name": name, "cmds": [{"type": "leave", "force": True}]})
                dismissed.add(name)
                state["dismissed"] += 1
                state["scouts"][name]["goal"] = None
        going = {o["name"] for o in batch}
        idle = 0
        for name, w in workers.items():
            if name in going:
                continue
            s = state["scouts"][name]
            here = (w["x"], w["y"])
            s["at"] = [round(here[0]), round(here[1])]
            goal = tuple(s["goal"]) if s.get("goal") else None
            error = w["error"]
            if error:
                # "walk: no path to X,Y": that chunk is lake or cliffs from here.
                try:
                    x, y = (float(v) for v in error.rsplit(" ", 1)[1].split(","))
                    wall = cell_of((x, y))
                    field.walls.add(wall)
                except (ValueError, IndexError):
                    wall = None
                if goal:
                    if wall == goal:
                        field.fail_side(goal, here)     # the goal itself: unreachable from this side
                    else:
                        field.fails[goal] = field.fails.get(goal, 0) + 0.5
                        if field.fails[goal] >= 2:
                            field.dead.add(goal)
            in_danger = cell_of(here) in field.blocked
            stale = (goal is None or goal in field.charted or goal in field.blocked or goal in field.dead
                     or error or (not w["doing"] and not w["queued"]))
            if not stale and not (changed and in_danger):
                continue
            if time.time() - loop_at > 3.0:
                continue   # the pass is full: the rest get their orders in the next one
            if goal in claims:
                del claims[goal]
            floor = max(state["muster"] - 96, math.dist(here, BASE) - 96)
            target, path = pick(field, here, taken, floor)
            if not target:
                idle += 1
                s["goal"] = None
                s["idle"] = s.get("idle", 0) + 1
                if s["idle"] >= 3:   # nothing left out here for this scout: dismissed where it stands
                    batch.append({"name": name, "cmds": [{"type": "leave", "force": True}]})
                    dismissed.add(name)
                    state["dismissed"] += 1
                continue
            s["goal"], s["idle"] = list(target), 0
            assigned += 1
            claims[target] = name
            taken |= claim_zone([target])
            batch.append({"name": name, "cmds": walk_orders(path)})

        # New scouts from the muster points, each to the frontier chunk nearest its muster point.
        room = cap - (len(workers) - len(dismissed & set(workers)))
        if room > 0 and gov.state != "throttle" and waiting <= max(8, len(workers) // 4):
            points = muster_points(field, state["muster"])
            free = [n for n in mine if n not in state["scouts"] and n not in dismissed]
            want_new = min(room, max(8, cap // 8), len(free))
            start_i = state["sent"]
            skip = set()
            for k in range(want_new):
                if not points:
                    break
                made = False
                for j in range(len(points)):
                    p = points[(start_i + k + j) % len(points)]
                    target, path = pick(field, p, taken, state["muster"] - 96, tries=2, skip=skip)
                    if target:
                        name = free.pop(0)
                        state["scouts"][name] = {"at": [p[0], p[1]], "goal": list(target), "born": int(now)}
                        taken |= claim_zone([target])
                        batch.append({"name": name, "spawn": p, "cmds": walk_orders(path)})
                        state["sent"] += 1
                        assigned += 1
                        made = True
                        break
                if not made:
                    break
        if batch:
            try:
                send(batch)
            except (OSError, ValueError) as problem:
                log(f"explore: orders not sent ({type(problem).__name__})")

        # Nothing open inside the reach: look further.
        # Stalled: there is room for scouts but nobody could be given a frontier chunk for two minutes.
        if assigned or standing or len(workers) >= cap:
            stalled = None
        else:
            stalled = stalled or now
            if now - stalled >= STALL:
                stalled = None
                if not field.frontier and field.reach < 20000:
                    field.set_reach(field.reach * 1.5)
                    state["reach"] = field.reach
                    log(f"explore: frontier used up; reach now {field.reach:.0f} tiles")
                # Otherwise every way on passes within 100 tiles of a nest: the scouts wait (never
                # closer); the minute report names the nests to clear (ENCLOSED, danger file).

        # The map round.
        if round_result is None and now >= round_at:
            round_result = {"pace": gov.scan_pace}
            threading.Thread(target=map_round, args=(sorted(field.charted), round_result), daemon=True).start()
        elif round_result is not None and round_result.get("done"):
            if round_result.get("error"):
                log("atlas: " + round_result["error"])
            else:
                patches = round_result["patches"]
                field.walls |= set(round_result["water"])
                counts, big, iron = patch_summary(patches, state["graves"])
                tables = patch_tables(patches, state["graves"])
                log("atlas: " + round_result["note"])
                log("PATCHES: " + "; ".join(patch_line(k, tables[k]) for k in sorted(tables)))
                spoken = []
                for res, r in new_finds(tables, state["announced"]):
                    log(f"NEW {res.upper()}: {r['amount']:,} at ({r['x']},{r['y']}), {r['dist']} tiles {r['bearing']}, nest {r['nest']}")
                    spoken.append((res, r))
                if spoken and state.get("primed") and state.get("spoke", 0) < now - 120:
                    state["spoke"] = now
                    res, r = max(spoken, key=lambda f: (f[0] == "uranium-ore", f[1]["amount"]))
                    text = f"探検隊が{bearing_ja(r['bearing'])}に{ANNOUNCE[res][1]}を見つけたのだ。{max(1, round(r['amount'] / 1e6))}百万あるのだ"
                    if len(spoken) > 1:
                        text += f"。ほかにも{len(spoken) - 1}か所見つけたのだ"
                    say(text)
                state["primed"] = True
                met = goal_all(tables, want)
                if met and not standing:
                    log(f"GOAL: {want} iron and {want} copper patches of 1M+, coal, uranium and oil clear of nests are known; "
                        f"standing exploration with {STANDING} scouts")
                standing = met
            round_result = None
            round_at = now + ROUND

        if now - minute >= 60:
            minute = now
            state["history"].append([int(now), len(field.charted), len(workers), state["lost"], round(gov.ups, 1),
                                     round(gov.rt, 3), gov.cap, waiting])
            state["history"] = state["history"][-3000:]
            # The nests that close the most frontier go to the danger file for bin/assault.
            state["blocking"] = blocking(field, state["nests"])
            shut = len(field.frontier) - field.open_out(0)
            if field.frontier and shut >= 0.9 * len(field.frontier) and now - state.get("enclosed_at", 0) > 900:
                state["enclosed_at"] = now
                top3 = ", ".join(f"({b['x']},{b['y']}) shuts {b['frontier']}" for b in state["blocking"][:3])
                log(f"ENCLOSED: {shut} of {len(field.frontier)} frontier chunks lie within {field.nest_r:.0f} tiles of a nest "
                    f"or {GRAVE_R:.0f} of a grave or cannot be reached; the scouts do not go closer. Clearing these opens the most: {top3}")
            publish_danger(state)
            try:
                lines = DIRECTOR_LOG.read_text(encoding="utf-8", errors="replace").split("\n")[-400:]
            except OSError:
                lines = []
            why = provoked(state, now, lines)
            if why and now - state.get("widened", 0) > 600 and state["muster"] < 2000:
                state["muster"] = round(state["muster"] * 1.5)
                state["widened"] = now
                state["observed"].append([int(now), why])
                log(f"PROVOKED: {why}: muster points now {state['muster']} tiles out")
            h = state["history"]
            rate = (h[-1][1] - h[-6][1]) / max(1, (h[-1][0] - h[-6][0]) / 60) if len(h) >= 6 else 0
            log(f"alive {len(workers)}/{cap} lost {state['lost']} sent {state['sent']} | {gov.ups:.1f} UPS rcon {gov.rt * 1000:.0f} ms "
                f"gen-wait {waiting} | charted {len(field.charted)} ({rate:.0f}/min) frontier {len(field.frontier)} "
                f"open {field.open_out(state['muster'] - 96)} | nests {len(state['nests'])} zones {len(kill_zones(state['graves']))} | idle {idle}")
        state["walls"] = sorted(field.walls - set(water))[-4000:]
        state["dead"] = sorted(field.dead)
        state["sides"] = {"%d:%d" % c: sorted(o) for c, o in field.sides.items() if c not in field.dead}
        state["cap"] = gov.cap
        state["now"] = {"at": int(now), "alive": len(workers), "cap": cap, "ups": round(gov.ups, 1), "rt": round(gov.rt, 3),
                        "charted": len(field.charted), "frontier": len(field.frontier), "open": field.open_out(state["muster"] - 96),
                        "waiting": waiting, "standing": standing, "health": gov.state, "nest_r": round(field.nest_r), "new": fresh_cells,
                        "counts": counts, "big": big, "iron": iron, "tables": tables, "reach": field.reach}
        save_state(state)
        time.sleep(max(0.5, PASS - (time.time() - loop_at)))


# --- commands --------------------------------------------------------------------------------

def status(state):
    n = state.get("now") or {}
    h = state.get("history") or []
    age = time.time() - n.get("at", 0)

    def rate(k):
        if len(h) <= k:
            return 0.0
        return (h[-1][1] - h[-1 - k][1]) / max(1e-9, (h[-1][0] - h[-1 - k][0]) / 60)
    print(f"explore: {'RUNNING' if age < 60 else f'NOT RUNNING (last pass {age / 60:.0f} min ago)'}"
          f"{' (standing: goal met)' if n.get('standing') else ''}")
    print(f"  scouts   alive {n.get('alive', 0)} / cap {n.get('cap', 0)} (max {state.get('top')}); sent {state.get('sent', 0)}, "
          f"lost {state.get('lost', 0)}, dismissed {state.get('dismissed', 0)}")
    print(f"  server   {n.get('ups', 0)} UPS, RCON {n.get('rt', 0) * 1000:.0f} ms, {n.get('waiting', 0)} chunks waiting for generation, "
          f"governor {n.get('health')}; throttled {len(state.get('throttles', []))} times")
    print(f"  map      {n.get('charted', 0)} chunks charted; {rate(1):.0f}/min now, {rate(10):.0f}/min over 10 min; "
          f"frontier {n.get('frontier', 0)} ({n.get('open', 0)} open), reach {n.get('reach', 0):.0f} tiles")
    print(f"  danger   {len(state.get('nests', {}))} nest chunks, {len(state.get('graves', []))} graves in "
          f"{len(kill_zones(state.get('graves', [])))} kill zones, muster {state.get('muster'):.0f} tiles out, "
          f"nests passed at {n.get('nest_r', NEST_R)} tiles")
    tables = n.get("tables")
    if tables:
        for k in sorted(tables):
            print(f"  patches  {patch_line(k, tables[k])}")
    else:
        big, counts = n.get("big") or {}, n.get("counts") or {}
        print("  patches  " + ", ".join(f"{k} {counts[k]} ({big.get(k, 0)} of 1M+)" for k in sorted(counts)))
    print(f"  goal     {state.get('want', 10)} iron + {state.get('want', 10)} copper of 1M+, coal, uranium, oil, all clear of nests: "
          f"{'met' if n.get('standing') else 'not yet'}")
    for t, why in state.get("observed", [])[-3:]:
        print(f"  observed {time.strftime('%H:%M', time.localtime(t))} {why}")


def print_patches(state, only=None):
    n = state.get("now") or {}
    tables = n.get("tables") or {"iron-ore": n.get("iron", [])}
    for res in sorted(tables):
        if only and not res.startswith(only):
            continue
        print(f"{res}: {patch_line(res, tables[res])}")
        print("     amount  centre          dist dir   nest grave")
        for r in tables[res]:
                print(f"{r['amount']:11,}  ({r['x']:6},{r['y']:6}) {r['dist']:5} {r['bearing']:4} "
                  f"{'-' if r['nest'] is None else r['nest']:>5} {'-' if r['grave'] is None else r['grave']:>5}"
                  f"{'  continues into uncharted ground' if r['partial'] else ''}")


def print_danger(state):
    zones = kill_zones(state.get("graves", []))
    print(f"{len(zones)} kill zones ({len(state.get('graves', []))} graves); file {DANGER.relative_to(ROOT)}")
    for z in zones[:40]:
        print(f"  ({z['x']:6},{z['y']:6})  deaths {z['deaths']:3}  radius {z['radius']:.0f}  {math.dist((z['x'], z['y']), BASE):.0f} from the base")


def main(argv):
    cmd = argv[0] if argv else "status"

    def opt(flag, default):
        return type(default)(argv[argv.index(flag) + 1]) if flag in argv else default
    if cmd == "run":
        os.environ.setdefault("EXPLORE_STDOUT", "1")
        supervise(fresh="--fresh" in argv, top=opt("--max", CAP_MAX), reach=opt("--reach", REACH), want=opt("--iron", 10))
    elif cmd == "start":
        rest = " ".join(argv[1:])
        subprocess.run(["tmux", "kill-window", "-t", "factorio:explore"], capture_output=True)
        subprocess.run(["tmux", "new-window", "-d", "-t", "factorio", "-n", "explore",
                        f"cd {ROOT} && bin/explore run {rest} 2>&1 | tee -a runtime/logs/explore.log"], check=True)
        print("explore: running in tmux window factorio:explore; log runtime/logs/explore.log")
    elif cmd == "stop":
        state = load_state()
        if state:
            state["stop"] = True
            save_state(state)
            print(f"explore: stopping; {len(state['scouts'])} scouts are dismissed where they stand")
    else:
        state = load_state()
        if not state or state.get("version") != 2:
            print("explore: not running")
        elif cmd == "patches":
            print_patches(state, argv[1] if len(argv) > 1 else None)
        elif cmd == "danger":
            print_danger(state)
        else:
            status(state)


if __name__ == "__main__":
    main(sys.argv[1:])
