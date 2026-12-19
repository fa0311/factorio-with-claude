"""Routes for walking workers over the known map (runtime/world.db).

  python3 -m agent.route X1 Y1 X2 Y2     plan one route and print its waypoints (and the time)
  python3 -m agent.route serve           answer the walks waiting for a route once (what the
                                         director does every pass)

The game's pathfinder is good over short distances and runs out of its step budget on a long
way round a lake or a cliff band (2026-12-20: workers at 633,-90 east of a lake got "no path" to
the base 630 tiles west). lua/modules/crew.lua therefore asks the pathfinder only for legs of at
most SEGMENT tiles, between waypoints planned here: A* on a grid of CELL-tile cells over the map
in world.db.

  - water and cliffs block a cell (a cell is water when most of its tiles are);
  - our buildings cost in proportion to the ground they cover, and a cell they cover all of is
    blocked (belts, rails, pipe-to-ground and the like are walked over and cost nothing);
  - trees and rocks cost nothing here: the pathfinder walks round them and a worker mines the
    one in its way;
  - ground near enemy nests and worms costs NEST_COST more per cell;
  - points the game found no way to (`avoid`, reported by crew.lua) block a disk of AVOID tiles;
  - ground never scanned counts as open: the pathfinder sees it when a leg gets there.

The cells of the path are pulled straight where the line between them crosses nothing blocked
and costs no more, then cut into legs of at most SEGMENT tiles. Only indexed, bounded queries
(the box around start and goal) are used, and no RCON call goes beyond two small ones per pass.
"""
import heapq
import json
import math
import sys
import time

from . import world

CELL = 2                 # tiles per cell side
MARGIN = 64              # tiles around the start-goal box that the search may use
MAX_CELLS = 300_000      # beyond this the cells are made coarser (a very long walk)
SEGMENT = 32             # tiles: the longest leg the pathfinder is asked for
MIN_LEG = 6              # tiles: a corner nearer than this to the last one is dropped
NEST_RADIUS = 24         # tiles around a spawner or worm that cost more
NEST_COST = 6            # extra cost per cell near enemies
AVOID = 3                # tiles: radius blocked around a point the game found no way to
OPEN = 3                 # tiles round the start and the goal that are never blocked
BUILDING_COST = 4        # extra cost of a cell fully covered by buildings (when not blocked)
BLOCKED_COVER = 0.95     # share of a cell covered by buildings that blocks it
WATER_TILES = 0.5        # share of a cell's tiles that are water that blocks it
CACHE_TTL = 120          # seconds a planned route is reused for the same cells
SERVE_BUDGET = 1.5       # seconds of planning per serve() call; the rest waits for the next pass

# Entity types a character walks over or through (their collision masks lack the character's
# layers player / is_object / train; read from the game 2026-12-20).
WALKABLE = (
    "transport-belt", "underground-belt", "splitter", "loader", "loader-1x1", "linked-belt",
    "straight-rail", "curved-rail-a", "curved-rail-b", "half-diagonal-rail", "legacy-straight-rail",
    "legacy-curved-rail", "rail-signal", "rail-chain-signal", "pipe-to-ground", "land-mine",
    "character-corpse", "corpse", "fire", "entity-ghost", "tile-ghost", "item-entity", "tree",
    "simple-entity", "character", "unit", "arrow", "deconstructible-tile-proxy", "item-request-proxy",
    "resource", "sticker", "smoke-with-trigger", "particle-source", "highlight-box", "rail-remnants",
)
ENEMY_TYPES = ("unit-spawner", "turret")

_cache = {}


class Grid:
    """Cells over the box (x1, y1) .. (x2, y2) in tiles; `cost` per cell, None = blocked."""

    def __init__(self, x1, y1, x2, y2, cell):
        self.cell = cell
        self.x0, self.y0 = math.floor(x1 / cell), math.floor(y1 / cell)
        self.w = math.floor(x2 / cell) - self.x0 + 1
        self.h = math.floor(y2 / cell) - self.y0 + 1
        n = self.w * self.h
        self.blocked = bytearray(n)
        self.cover = [0.0] * n     # tiles covered by buildings
        self.water = [0] * n       # water tiles
        self.extra = [0.0] * n     # nest cost

    def index(self, x, y):
        """Cell index of tile position (x, y), or None outside the grid."""
        cx, cy = math.floor(x / self.cell) - self.x0, math.floor(y / self.cell) - self.y0
        if 0 <= cx < self.w and 0 <= cy < self.h:
            return cy * self.w + cx
        return None

    def centre(self, i):
        cy, cx = divmod(i, self.w)
        return ((cx + self.x0 + 0.5) * self.cell, (cy + self.y0 + 0.5) * self.cell)

    def cells_of(self, x1, y1, x2, y2):
        """(index, overlap area in tiles) of every cell the box overlaps."""
        c = self.cell
        for cy in range(max(0, math.floor(y1 / c) - self.y0), min(self.h, math.floor(y2 / c) - self.y0 + 1)):
            top = (cy + self.y0) * c
            oy = min(y2, top + c) - max(y1, top)
            if oy <= 0:
                continue
            for cx in range(max(0, math.floor(x1 / c) - self.x0), min(self.w, math.floor(x2 / c) - self.x0 + 1)):
                left = (cx + self.x0) * c
                ox = min(x2, left + c) - max(x1, left)
                if ox > 0:
                    yield cy * self.w + cx, ox * oy

    def finish(self):
        """Turn the counts into blocked cells and costs."""
        area = self.cell * self.cell
        self.cost = [1.0] * (self.w * self.h)
        for i in range(self.w * self.h):
            if self.water[i] > WATER_TILES * area or self.cover[i] >= BLOCKED_COVER * area:
                self.blocked[i] = 1
            else:
                self.cost[i] = 1.0 + BUILDING_COST * min(1.0, self.cover[i] / area) + self.extra[i]


def build_grid(db, start, goal, avoid=(), cell=CELL):
    x1, x2 = sorted((start[0], goal[0]))
    y1, y2 = sorted((start[1], goal[1]))
    margin = max(MARGIN, 0.25 * math.dist(start, goal))
    x1, y1, x2, y2 = x1 - margin, y1 - margin, x2 + margin, y2 + margin
    while ((x2 - x1) / cell) * ((y2 - y1) / cell) > MAX_CELLS:
        cell *= 2
    g = Grid(x1, y1, x2, y2, cell)
    x1, y1 = g.x0 * cell, g.y0 * cell                       # the ground the cells cover
    x2, y2 = (g.x0 + g.w) * cell, (g.y0 + g.h) * cell
    walk =",".join("?" * len(WALKABLE))
    for kind, x, y, bx1, by1, bx2, by2, force in world.overlapping(
            db, (x1, y1, x2, y2), columns="type, x, y, x1, y1, x2, y2, force",
            where=f"type not in ({walk})", params=WALKABLE):
        if kind == "cliff":
            for i, _ in g.cells_of(bx1, by1, bx2, by2):
                g.blocked[i] = 1
        elif force == "enemy":
            if kind in ENEMY_TYPES:
                for i, _ in g.cells_of(x - NEST_RADIUS, y - NEST_RADIUS, x + NEST_RADIUS, y + NEST_RADIUS):
                    g.extra[i] = NEST_COST
            for i, a in g.cells_of(bx1, by1, bx2, by2):
                g.cover[i] += a
        else:
            for i, a in g.cells_of(bx1, by1, bx2, by2):
                g.cover[i] += a
    for x, y in db.execute("select x, y from water where x between ? and ? and y between ? and ?",
                           (x1, x2 - 1, y1, y2 - 1)):
        i = g.index(x + 0.5, y + 0.5)
        if i is not None:
            g.water[i] += 1
    g.finish()
    for ax, ay in avoid or ():
        for i, _ in g.cells_of(ax - AVOID, ay - AVOID, ax + AVOID, ay + AVOID):
            g.blocked[i] = 1
    return g


def astar(g, s, t):
    """Cheapest 8-connected way from cell s to cell t (no corner cutting), as a list of cells."""
    w, n = g.w, g.w * g.h
    blocked, cost = g.blocked, g.cost
    tx, ty = t % w, t // w
    dist = {s: 0.0}
    came = {}
    heap = [(0.0, s)]
    done = bytearray(n)
    steps = ((1, 0, 1.0), (-1, 0, 1.0), (0, 1, 1.0), (0, -1, 1.0),
             (1, 1, 1.4142), (1, -1, 1.4142), (-1, 1, 1.4142), (-1, -1, 1.4142))
    while heap:
        _, i = heapq.heappop(heap)
        if i == t:
            path = [t]
            while path[-1] != s:
                path.append(came[path[-1]])
            return path[::-1]
        if done[i]:
            continue
        done[i] = 1
        x, y = i % w, i // w
        base = dist[i]
        for dx, dy, step in steps:
            nx, ny = x + dx, y + dy
            if not (0 <= nx < w and 0 <= ny < g.h):
                continue
            j = ny * w + nx
            if blocked[j] or done[j]:
                continue
            if dx and dy and (blocked[y * w + nx] or blocked[ny * w + x]):
                continue  # no squeezing diagonally between two blocked cells
            d = base + step * (cost[i] + cost[j]) / 2
            if d < dist.get(j, math.inf):
                dist[j] = d
                came[j] = i
                hx, hy = abs(nx - tx), abs(ny - ty)
                heapq.heappush(heap, (d + max(hx, hy) + 0.4142 * min(hx, hy), j))
    return None


def _line(g, i, j):
    """Cells a straight line from the centre of cell i to the centre of cell j passes through
    (supercover: both cells at a diagonal step)."""
    w = g.w
    x0, y0, x1, y1 = i % w, i // w, j % w, j // w
    dx, dy = abs(x1 - x0), abs(y1 - y0)
    sx, sy = (1 if x1 > x0 else -1), (1 if y1 > y0 else -1)
    x, y, err = x0, y0, dx - dy
    out = [i]
    while (x, y) != (x1, y1):
        e2 = 2 * err
        if e2 > -dy and e2 < dx:   # a diagonal step: the line touches both neighbours
            out.append(y * w + x + sx)
            out.append((y + sy) * w + x)
        if e2 > -dy:
            err -= dy
            x += sx
        if e2 < dx:
            err += dx
            y += sy
        out.append(y * w + x)
    return out


def smooth(g, cells):
    """Pull the path straight: from each kept cell, the furthest later cell that a straight line
    reaches over nothing blocked and at no more cost per cell than the path itself."""
    if len(cells) <= 2:
        return cells
    out, i = [cells[0]], 0
    while i < len(cells) - 1:
        best = i + 1
        worst = max(g.cost[c] for c in cells[i:i + 2])
        for j in range(i + 2, len(cells)):
            worst = max(worst, g.cost[cells[j]])
            line = _line(g, cells[i], cells[j])
            if any(g.blocked[c] for c in line) or max(g.cost[c] for c in line) > worst + 1e-9:
                continue
            best = j
        out.append(cells[best])
        i = best
    return out


def plan(db, start, goal, avoid=()):
    """Waypoints (x, y) between start and goal, without either, every at most SEGMENT tiles
    apart: [] when a straight leg reaches the goal, None when the known map has no way."""
    g = build_grid(db, start, goal, avoid)
    s, t = g.index(*start), g.index(*goal)
    # The ground right round the worker and the goal is left to the pathfinder: the worker may
    # stand pressed against a cliff, and the goal may be a chest, a turret or a cliff's corner
    # (the cliffs' boxes here are the bounding boxes of slanted shapes, larger than the cliffs).
    for x, y in (start, goal):
        for i, _ in g.cells_of(x - OPEN, y - OPEN, x + OPEN, y + OPEN):
            if not g.water[i] * 2 > g.cell * g.cell:
                g.blocked[i] = 0
    g.blocked[s] = g.blocked[t] = 0
    cells = astar(g, s, t)
    if cells is None:
        return None
    corners = [start]
    inner = [g.centre(c) for c in smooth(g, cells)[1:-1]] + [goal]
    for k, p in enumerate(inner):
        # A corner a few tiles from the last one (a jog through a costly cell) is left to the leg's
        # pathfinder, as long as the leg it joins stays short.
        if p != goal and math.dist(corners[-1], p) < MIN_LEG and math.dist(corners[-1], inner[k + 1]) <= SEGMENT:
            continue
        corners.append(p)
    points = []
    for a, b in zip(corners, corners[1:]):
        n = max(1, math.ceil(math.dist(a, b) / SEGMENT))
        for k in range(1, n + 1):
            points.append((round(a[0] + (b[0] - a[0]) * k / n, 1), round(a[1] + (b[1] - a[1]) * k / n, 1)))
    return points[:-1]   # the goal is the walk's own


def cached_plan(db, start, goal, avoid=(), now=None):
    now = time.time() if now is None else now
    key = (round(start[0] / CELL), round(start[1] / CELL), round(goal[0] / CELL), round(goal[1] / CELL),
           tuple(tuple(a) for a in avoid or ()))
    hit = _cache.get(key)
    if hit and now - hit[0] < CACHE_TTL:
        return hit[1]
    points = plan(db, start, goal, avoid)
    if len(_cache) > 500:
        _cache.clear()
    _cache[key] = (now, points)
    return points


def answer(db, wants, budget=SERVE_BUDGET):
    """{name: {id, via}} for the walks in `wants` (route_wanted's list), as far as the time budget goes."""
    out, until = {}, time.monotonic() + budget
    for want in wants:
        if time.monotonic() > until:
            break
        via = cached_plan(db, tuple(want["from"]), tuple(want["to"]), want.get("avoid") or ())
        out[want["name"]] = {"id": want["id"]} if via is None else {"id": want["id"], "via": [list(p) for p in via]}
    return out


def serve(call=None):
    """One round: read the walks waiting for a route from the game, plan, answer. Returns how many
    were answered. `call` is agent.crew.call (a parameter for the tests)."""
    if call is None:
        from .crew import call
    raw = call("route_wanted")
    if not raw or not raw.startswith("["):
        return 0
    wants = json.loads(raw)
    if not wants:
        return 0
    with world.reading() as db:
        answers = answer(db, wants)
    if answers:
        call("route_give", json.dumps(answers, ensure_ascii=False))
    return len(answers)


def main():
    args = sys.argv[1:]
    if args == ["serve"]:
        print(serve())
        return
    if len(args) != 4:
        sys.exit(__doc__)
    x1, y1, x2, y2 = map(float, args)
    t0 = time.monotonic()
    with world.reading() as db:
        points = plan(db, (x1, y1), (x2, y2))
    ms = (time.monotonic() - t0) * 1000
    print(json.dumps(points), f"({ms:.0f} ms)")


if __name__ == "__main__":
    main()
