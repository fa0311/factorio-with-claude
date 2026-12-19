"""Safe paths: keep workers and plans away from enemy nests.

The game's pathfinder takes the shortest way and knows nothing of biters. On 2026-12-20 between
00:10 and 00:40 the sentinel logged 30 workers killed, nearly all on the way between the base
and the north-west coal, within 30-90 tiles of the nests at (-413,-198) and (-425,-182). A player
walks around a nest; this module does the same for script-driven workers and plan generators.

The rule (docs/defense.md, "巣を避ける"):
  - no walk leg passes within `clearance(nest)` of a known nest: a leg that would is split by
    waypoints around the nest's circle (walks(), detour());
  - no plan puts an entity there (bin/lint rule "nest", agent/guards.py), and no ring post or
    emergency guard is chosen there (agent/perimeter.py, director.guard_spot): the ground near a
    nest is bin/assault's, and builders that go there die;
  - where the goal itself lies inside a nest's circle (a turret that fights it), only the other
    nests are walked around.

Nests come from runtime/threat-nests.json (bin/threat writes it every minute; no RCON here).
A nest the pollution cloud reaches (cloud_gap <= 1) sends attack parties that wander between it
and its targets, so it is given a wider berth than a quiet one.

  bin/... python3 -m agent.safepath X1 Y1 X2 Y2    print the waypoints of one walk
"""
import json
import math
import sys

from .paths import RUNTIME

NESTS = RUNTIME / "threat-nests.json"
CLEAR_HOT = 80     # tiles: three chunks round a nest the cloud reaches: its guards, its gathering parties and the start of its attack lane (deaths 00:10-00:40 lay 30-110 tiles out)
CLEAR_QUIET = 40   # tiles: around any other nest (guards stand 10-15 tiles out, worms reach 25-38)
MARGIN = 1.15      # waypoints stand this far out of the circle, so the pathfinder's own bends keep clear
DEPTH = 6          # detour levels before a leg is left as it is
STEP = 40          # degrees between two waypoints round one circle (chord sag: 1 - cos 20 = 6% of the radius)
WAYPOINT_RADIUS = 6


def load(path=NESTS):
    """[(x, y, clearance)] of every known nest."""
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for n in rows if isinstance(rows, list) else []:
        if not isinstance(n, dict) or "x" not in n:
            continue
        gap = n.get("cloud_gap")
        hot = gap is not None and gap <= 1
        out.append((float(n["x"]), float(n["y"]), CLEAR_HOT if hot else CLEAR_QUIET))
    return merge(out)


def merge(nests):
    """Nests whose circles hold each other's centres become one circle around both: a detour
    around one would otherwise lead into the next."""
    nests = list(nests)
    joined = True
    while joined:
        joined = False
        for i in range(len(nests)):
            for j in range(i + 1, len(nests)):
                (ax, ay, ar), (bx, by, br) = nests[i], nests[j]
                d = math.dist((ax, ay), (bx, by))
                if d < ar + br:          # the circles meet: no way between them
                    r = (d + ar + br) / 2
                    k = 0.5 if d == 0 else (r - ar) / d
                    nests[i] = (ax + (bx - ax) * k, ay + (by - ay) * k, r)
                    del nests[j]
                    joined = True
                    break
            if joined:
                break
    return nests


def near(pt, nests, extra=0.0):
    """The first nest whose circle (plus `extra`) holds pt, or None."""
    for n in nests:
        if math.dist(pt, n[:2]) < n[2] + extra:
            return n
    return None


def _closest(a, b, c):
    """The point of segment a-b closest to c, and its parameter."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    ll = dx * dx + dy * dy
    t = 0.0 if ll == 0 else max(0.0, min(1.0, ((c[0] - a[0]) * dx + (c[1] - a[1]) * dy) / ll))
    return (a[0] + t * dx, a[1] + t * dy), t


def detour(a, b, nests, depth=DEPTH):
    """Waypoints (not counting a and b) for a walk from a to b that keeps out of every nest's
    circle that holds neither end."""
    if depth <= 0:
        return []
    worst, wt = None, 2.0
    for n in nests:
        c, r = n[:2], n[2]
        if math.dist(a, c) < r or math.dist(b, c) < r:
            continue           # an end inside: this nest cannot be walked around
        p, t = _closest(a, b, c)
        if math.dist(p, c) < r and t < wt:
            worst, wt = n, t   # the first circle on the way
    if worst is None:
        return []
    (cx, cy), r = worst[:2], worst[2]
    pts = [push(w, nests) for w in arc(a, b, (cx, cy), r)]
    out, at = [], a
    for w in pts + [b]:
        # Each leg is checked against every nest again (a way round one may meet the next).
        out += detour(at, w, nests, depth - 1)
        if w is not b:
            out.append((round(w[0], 1), round(w[1], 1)))
        at = w
    return out


def push(w, nests):
    """A waypoint that fell into another nest's circle, moved straight out of it."""
    for _ in range(3):
        n = near(w, nests)
        if not n:
            break
        dx, dy = w[0] - n[0], w[1] - n[1]
        d = math.hypot(dx, dy) or 1.0
        w = (n[0] + dx / d * n[2] * MARGIN, n[1] + dy / d * n[2] * MARGIN)
    return w


def _cuts(a, b, c, r):
    p, _ = _closest(a, b, c)
    return math.dist(p, c) < r - 1e-6


def arc(a, b, c, r):
    """Waypoints round the circle (c, r) from a's side to b's, on the side the straight line
    passes: points on a circle of MARGIN * r, at most STEP degrees apart (the chords between
    them stay out of r), the first and last that a and b see directly."""
    cx, cy = c
    p, _ = _closest(a, b, c)
    side = math.atan2(p[1] - cy, p[0] - cx)
    if math.dist(p, c) < 1e-6:
        side = math.atan2(b[0] - a[0], -(b[1] - a[1]))   # through the centre: the left side
    ta, tb = math.atan2(a[1] - cy, a[0] - cx), math.atan2(b[1] - cy, b[0] - cx)

    def norm(x):
        return (x + math.pi) % (2 * math.pi) - math.pi
    # Go from ta to tb the way that passes `side`.
    span = norm(tb - ta)
    if not (min(0, span) <= norm(side - ta) <= max(0, span)) or (span >= 0) != (norm(side - ta) >= 0):
        span = span - math.copysign(2 * math.pi, span) if span else 2 * math.pi
    k = MARGIN * r
    n = max(2, math.ceil(abs(span) / math.radians(STEP)) + 1)
    ring = [(cx + k * math.cos(ta + span * i / (n - 1)), cy + k * math.sin(ta + span * i / (n - 1))) for i in range(n)]
    seen_a = [not _cuts(a, q, c, r) for q in ring]
    seen_b = [not _cuts(q, b, c, r) for q in ring]
    both = [i for i in range(n) if seen_a[i] and seen_b[i]]
    if both:
        return [ring[both[len(both) // 2]]]
    # Keep from the last point a sees to the first point b sees.
    first = max((i for i in range(n) if seen_a[i]), default=0)
    last = min((i for i in range(n) if seen_b[i]), default=n - 1)
    return ring[first:last + 1] if first <= last else ring


def walks(cmds, start, nests=None):
    """The command list with a walk to each waypoint put before every walk whose leg (from the
    last walk's goal, `start` at first) passes a nest. Other commands are left as they are."""
    nests = load() if nests is None else nests
    if not nests:
        return list(cmds)
    out, at = [], tuple(start) if start else None
    for c in cmds:
        if isinstance(c, dict) and c.get("type") == "walk" and "x" in c and "y" in c:
            goal = (c["x"], c["y"])
            # start None: the first leg is the worker's own; a waypoint already put is kept as it is
            for w in detour(at, goal, nests) if at and not c.get("via") else ():
                out.append({"type": "walk", "x": w[0], "y": w[1], "radius": WAYPOINT_RADIUS, "via": True})
            at = goal
        out.append(c)
    return out


def main():
    a = (float(sys.argv[1]), float(sys.argv[2]))
    b = (float(sys.argv[3]), float(sys.argv[4]))
    nests = load()
    for w in detour(a, b, nests):
        print(f"{w[0]:g},{w[1]:g}  {'IN ' + str(near(w, nests)) if near(w, nests) else ''}")


if __name__ == "__main__":
    main()
