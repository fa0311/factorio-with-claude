"""Scout uncharted ground: a worker walks there and back, and the map is charted around it.

  bin/scout route [AREA] [options]     dry run: the route, its length and time, the nests it
                                       keeps away from (reads the game: nests, charted chunks)
  bin/scout route --offline [AREA]     the same from docs/defense.md, every chunk taken as uncharted
  bin/scout charted [AREA]             which chunks of AREA are charted (read-only, cheap)
  bin/scout go [AREA] [options]        send the scout, follow it, bring it home, scan the area

  AREA = X1 Y1 X2 Y2 in tiles (default: the west oil field, -288 -192 -224 -128)
  --home X Y          where the scout starts and ends (default -40 -150, the base's north-west)
  --clearance N       keep this far from every nest centre (default 72)
  --worker NAME       the crew name to use (default: scout); spawned at home, sent away at the end
  --player NAME       instead drive this connected player's character (bin/crew adopt) under the
                      player's own name; it is only unregistered at the end, never removed.
                      The director leaves alone only the names in its PLAYERS ({"Claude"}).
  --scan X1 Y1 X2 Y2  what to copy into runtime/world.db afterwards (default -288 -192 -96 -128)
  --no-scan           do not scan

No charting by script: the map is revealed only by the game itself around what walks there.
`go` watches the chunk under the scout; if the scout stands in an uncharted chunk for 15 s
and it stays uncharted, this character does not chart (a script-made character has no player),
so it turns back and says so: use --player, or a radar. The area is scanned only when every
chunk in it is charted. Every call to the game is small: a handful of chunk flags and one
worker's position every 3 seconds; the nest list once (bin/threat's query).
"""
import json
import math
import sys
import time

from . import crew, rcon

FIELD_AREA = (-288, -192, -224, -128)       # chunks -9..-8 x -6..-5: the six wells and a margin
SCAN_AREA = (-288, -192, -96, -128)          # the field and the corridor east of it
HOME = (-40.0, -150.0)
CLEARANCE = 72
LEG = 40                                    # longest single walk order (tiles)
SPEED = 8.0                                 # tiles per second a worker makes good (runs 9)
POLL = 3.0
NO_CHART_AFTER = 15.0                       # seconds in an uncharted chunk before giving up
TIMEOUT = 900
# Nests when the game is not asked (docs/defense.md and bin/threat, 2026-12-19).
KNOWN_NESTS = [(-249.75, -55.25), (-104.2, -271.8), (-311.25, -272.5), (-243.5, 91.2), (108.5, -147.5)]

POLL_LUA = r'''
local s, f = game.surfaces[1], game.forces.player
local q = helpers.json_to_table([==[%s]==])
local out = {charted = {}}
for i, c in ipairs(q.chunks) do out.charted[i] = f.is_chunk_charted(s, {c[1], c[2]}) end
local crew = storage.claude and storage.claude.crew
local w = q.worker and crew and crew.workers[q.worker]
if w and w.entity.valid then
  local e = w.entity
  local p = e.player or e.associated_player
  out.worker = {x = e.position.x, y = e.position.y, doing = w.cmd and w.cmd.type or "", queued = #w.queue,
                error = w.error or "", player = p and p.name or "", health = e.get_health_ratio()}
end
rcon.print(helpers.table_to_json(out))
'''


# --- geometry ------------------------------------------------------------------------------

def chunks_of(area):
    x1, y1, x2, y2 = area
    return [(cx, cy) for cx in range(math.floor(x1 / 32), math.ceil(x2 / 32))
            for cy in range(math.floor(y1 / 32), math.ceil(y2 / 32))]


def centre(c):
    return (c[0] * 32 + 16.0, c[1] * 32 + 16.0)


def chunk_at(p):
    return (math.floor(p[0] / 32), math.floor(p[1] / 32))


def seg_dist(p, a, b):
    """Distance from point p to segment a-b."""
    ax, ay = a
    dx, dy = b[0] - ax, b[1] - ay
    L = dx * dx + dy * dy
    t = 0 if L == 0 else max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / L))
    return math.hypot(p[0] - ax - t * dx, p[1] - ay - t * dy)


def safe(a, b, nests, clearance):
    return all(seg_dist(n, a, b) >= clearance for n in nests)


def ring(nests, clearance, k=12):
    """Detour points around every nest, just outside the clearance circle (the polygon through
    them stays outside the circle)."""
    r = clearance / math.cos(math.pi / k) + 2
    return [(n[0] + r * math.cos(2 * math.pi * i / k), n[1] + r * math.sin(2 * math.pi * i / k))
            for n in nests for i in range(k)]


def shortest(a, b, nests, clearance, detours):
    """Shortest safe polyline a -> b through the detour points (visibility graph + Dijkstra).
    Returns (points, length) or (None, inf)."""
    import heapq
    nodes = [a, b] + [d for d in detours if all(math.dist(d, n) >= clearance for n in nests)]
    best, prev, heap = {0: 0.0}, {}, [(0.0, 0)]
    while heap:
        cost, i = heapq.heappop(heap)
        if i == 1:
            break
        if cost > best[i]:
            continue
        for j in range(len(nodes)):
            if j != i and safe(nodes[i], nodes[j], nests, clearance):
                c = cost + math.dist(nodes[i], nodes[j])
                if c < best.get(j, math.inf):
                    best[j], prev[j] = c, i
                    heapq.heappush(heap, (c, j))
    if 1 not in best:
        return None, math.inf
    path, i = [b], 1
    while i != 0:
        i = prev[i]
        path.append(nodes[i])
    return path[::-1], best[1]


def plan_route(start, targets, home, nests, clearance):
    """Visit every target (nearest first, by safe walking distance), then go home.
    Returns (polyline, length, unreachable targets)."""
    detours = ring(nests, clearance)
    reach = [t for t in targets if all(math.dist(t, n) >= clearance for n in nests)]
    lost = [t for t in targets if t not in reach]
    line, total, here = [start], 0.0, start
    todo = list(reach)
    while todo:
        options = [(shortest(here, t, nests, clearance, detours), t) for t in todo]
        (path, length), t = min(options, key=lambda o: o[0][1])
        if path is None:
            lost += todo
            break
        line += path[1:]
        total += length
        here = t
        todo.remove(t)
    path, length = shortest(here, home, nests, clearance, detours)
    if path is None:
        raise SystemExit(f"no safe way home from {here} with clearance {clearance}")
    line += path[1:]
    return line, total + length, lost


def subdivide(line, step=LEG):
    out = [line[0]]
    for a, b in zip(line, line[1:]):
        n = max(1, math.ceil(math.dist(a, b) / step))
        for k in range(1, n + 1):
            out.append((a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n))
    return out


def walk_orders(points, last_radius=2):
    """Crew walk commands; a loose radius on the way (the ground there is not known)."""
    return [{"type": "walk", "x": round(x, 1), "y": round(y, 1), "radius": last_radius if i == len(points) - 1 else 4}
            for i, (x, y) in enumerate(points)]


# --- the game (read-only) ------------------------------------------------------------------

def nests_now():
    from . import threat
    return [(n["x"], n["y"]) for n in threat.observe()["nests"]]


def poll(chunks, worker=None):
    out = json.loads(rcon.lua(POLL_LUA % json.dumps({"chunks": [list(c) for c in chunks], "worker": worker})).strip())
    charted = out.get("charted") or []
    if isinstance(charted, dict):  # table_to_json of a sparse table
        charted = [charted.get(str(i + 1), False) for i in range(len(chunks))]
    return dict(zip(chunks, charted)), out.get("worker")


# --- commands ------------------------------------------------------------------------------

def describe(line, length, lost, nests, clearance, uncharted):
    print(f"route: {len(line)} points, {length:.0f} tiles, about {length / SPEED / 60:.1f} min of walking")
    for p in line:
        near = min(nests, key=lambda n: math.dist(n, p))
        print(f"  ({p[0]:7.1f}, {p[1]:7.1f})   nearest nest ({near[0]:.0f},{near[1]:.0f}) at {math.dist(near, p):.0f}")
    worst = min(seg_dist(n, a, b) for a, b in zip(line, line[1:]) for n in nests)
    print(f"closest approach to any nest: {worst:.0f} tiles (clearance {clearance})")
    print(f"chunks to chart: {len(uncharted)} {sorted(uncharted)}")
    if lost:
        print(f"left out (inside a nest's clearance): {lost}")


def route_cmd(area, home, clearance, offline=False):
    chunks = chunks_of(area)
    if offline:
        nests, charted = KNOWN_NESTS, {c: False for c in chunks}
    else:
        nests = nests_now()
        charted, _ = poll(chunks)
    todo = [c for c in chunks if not charted[c]]
    if not todo:
        print(f"every chunk of {area} is charted already: nothing to scout")
        return None
    line, length, lost = plan_route(home, [centre(c) for c in todo], home, nests, clearance)
    describe(line, length, lost, nests, clearance, todo)
    return line


def go(area, home, clearance, worker="scout", player=None, scan_area=SCAN_AREA, do_scan=True):
    chunks = chunks_of(area)
    nests = nests_now()
    charted, _ = poll(chunks)
    todo = {c for c in chunks if not charted[c]}
    if not todo:
        print("already charted")
    else:
        line, length, lost = plan_route(home, [centre(c) for c in sorted(todo)], home, nests, clearance)
        describe(line, length, lost, nests, clearance, sorted(todo))
        spawned = adopted = False
        if player:
            # The director sends idle off-roster workers home with `leave`, which would remove
            # a character whose player is in remote view: drive it under the player's own name.
            worker = player
            if player not in crew.status():
                print("adopt", player, "->", crew.call("adopt", worker, player))
                adopted = True
        else:
            got = crew.spawn(worker, *home)
            if got not in ("ok",):
                raise SystemExit(f"cannot spawn {worker}: {got} (another scout out? bin/crew status)")
            spawned = True
        try:
            result = follow(worker, chunks, todo, home, nests, clearance)
        finally:
            if spawned:
                print("leave:", crew.order(worker, [{"type": "leave"}]))
            elif adopted:
                print("dismiss:", crew.call("dismiss", worker))
        print(result)
    charted, _ = poll(chunks)
    missing = sorted(c for c in chunks if not charted[c])
    if missing:
        raise SystemExit(f"not charted yet: {missing}; no scan (the area stays unknown in world.db)")
    scan_ok, _ = poll(chunks_of(scan_area))
    scan_missing = sorted(c for c, ok in scan_ok.items() if not ok)
    if not do_scan:
        return
    if scan_missing:
        print(f"scan area has uncharted chunks {scan_missing}: scanning only {area}")
        scan_area = area
    from . import world
    db = world.scan(tuple(scan_area))
    n = db.execute("select count(*) from resource where name = 'crude-oil' and x >= ? and x < ? and y >= ? and y < ?",
                   scan_area).fetchone()[0]
    print(f"scanned {scan_area}: {n} crude-oil tiles; next: bin/oil-west")


def follow(worker, chunks, todo, home, nests, clearance):
    """Send the scout and watch it until it is home. Re-plans when chunks get charted on the
    way (no need to walk into them), turns back when this character does not chart."""
    todo = set(todo)
    _, w = poll(chunks, worker)
    if not w:
        return f"{worker}: not in the crew"
    here = (w["x"], w["y"])

    def send(from_, targets):
        line, length, _ = plan_route(from_, [centre(c) for c in sorted(targets)], home, nests, clearance)
        crew.order(worker, walk_orders(subdivide(line)[1:]), replace=True)
        return length

    send(here, todo)
    deadline, last, dark, turned = time.time() + TIMEOUT, time.time(), 0.0, None
    while time.time() < deadline:
        time.sleep(POLL)
        charted, w = poll(chunks, worker)
        now = time.time()
        if not w:
            return f"{worker} is gone (killed?) near {here}"
        here = (w["x"], w["y"])
        if w["error"]:
            print(f"  {worker}: {w['error']} at {here}: heading home")
            crew.order(worker, walk_orders(subdivide(plan_route(here, [], home, nests, clearance)[0])[1:]), replace=True)
            turned = turned or "blocked: " + w["error"]
        if chunk_at(here) in charted and not charted[chunk_at(here)]:
            dark += now - last
        last = now
        if dark >= NO_CHART_AFTER and not turned:
            turned = (f"{worker} stood {dark:.0f} s in uncharted chunk {chunk_at(here)} and it stayed uncharted: "
                      "this character does not chart. Use --player NAME (a connected player's character) or a radar.")
            print("  " + turned)
            send(here, set())
            continue
        left = {c for c in todo if not charted[c]}
        reached = {c for c in left if math.dist(centre(c), here) < 8}
        if not turned and left - reached != todo:
            todo = left - reached
            length = send(here, todo)
            print(f"  at ({here[0]:.0f},{here[1]:.0f}): {len(todo)} chunks left, {length:.0f} tiles to go")
        if not w["doing"] and not w["queued"] and math.dist(here, home) < 6:
            got = sum(1 for c in chunks if charted[c])
            return turned or f"{worker} is home; {got}/{len(chunks)} chunks charted"
    return f"timed out after {TIMEOUT} s at {here}"


def main():
    args = sys.argv[1:]
    if not args or args[0] not in ("route", "go", "charted"):
        sys.exit(__doc__)
    cmd, rest = args[0], args[1:]
    opts = {"home": HOME, "clearance": CLEARANCE, "worker": "scout", "player": None, "scan": SCAN_AREA}
    flags, nums = set(), []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a == "--home":
            opts["home"] = (float(rest[i + 1]), float(rest[i + 2]))
            i += 3
        elif a == "--scan":
            opts["scan"] = tuple(int(v) for v in rest[i + 1:i + 5])
            i += 5
        elif a in ("--clearance", "--worker", "--player"):
            opts[a[2:]] = float(rest[i + 1]) if a == "--clearance" else rest[i + 1]
            i += 2
        elif a.startswith("--"):
            flags.add(a)
            i += 1
        else:
            nums.append(int(a))
            i += 1
    area = tuple(nums[:4]) if len(nums) >= 4 else FIELD_AREA
    if cmd == "charted":
        charted, _ = poll(chunks_of(area))
        for c, ok in sorted(charted.items()):
            print(f"chunk {c}  x {c[0] * 32}..{c[0] * 32 + 31}  y {c[1] * 32}..{c[1] * 32 + 31}  {'charted' if ok else 'UNCHARTED'}")
    elif cmd == "route":
        line = route_cmd(area, opts["home"], opts["clearance"], offline="--offline" in flags)
        if line:
            print("walk orders:", len(walk_orders(subdivide(line)[1:])))
    else:
        go(area, opts["home"], opts["clearance"], worker=opts["worker"], player=opts["player"],
           scan_area=opts["scan"], do_scan="--no-scan" not in flags)
