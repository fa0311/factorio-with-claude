"""The size of the factory, so that rules scale with it instead of using fixed numbers.

The user's rule (2026-12-19): no magic absolute numbers for distances, counts or budgets;
derive them from the factory as it is now. Game physics (weapon ranges, recipe times, belt
speeds, wire reach) stay constants - they do not change when the factory grows.

  extent()   -> {"box": (x1, y1, x2, y2), "centre": (x, y), "span": tiles corner to corner,
                 "radius": tiles from the centre to the farthest planned entity,
                 "entities": planned entities, "plans": number of plans}
  frac(f)    -> f * span   (a distance as a share of the factory)
  income()   -> {item: per minute} from runtime/census.json (the last 10 minutes)
  share(item, f) -> f * income of item per minute

Everything is read from files (plans/*.json, runtime/census.json); nothing calls the game.
The result is cached for 60 s.
"""
import json
import math
import time

from .paths import ROOT

PLANS = ROOT / "plans"
CENSUS = ROOT / "runtime" / "census.json"
_cache = {}


def extent(fresh=False):
    now = time.time()
    if not fresh and _cache.get("until", 0) > now:
        return _cache["extent"]
    xs, ys, n, plans = [], [], 0, 0
    for path in PLANS.glob("*.json"):
        try:
            ents = json.loads(path.read_text(encoding="utf-8")).get("entities") or []
        except (OSError, ValueError):
            continue
        if not ents:
            continue
        plans += 1
        for e in ents:
            if "x" in e and "y" in e:
                xs.append(e["x"])
                ys.append(e["y"])
                n += 1
    if not xs:
        out = {"box": (0, 0, 0, 0), "centre": (0, 0), "span": 1.0, "radius": 1.0, "entities": 0, "plans": 0}
    else:
        box = (min(xs), min(ys), max(xs), max(ys))
        cx, cy = sum(xs) / n, sum(ys) / n
        radius = max(math.dist((cx, cy), p) for p in zip(xs, ys))
        out = {"box": box, "centre": (cx, cy), "span": max(1.0, math.dist(box[:2], box[2:])),
               "radius": max(1.0, radius), "entities": n, "plans": plans}
    _cache.update(extent=out, until=now + 60)
    return out


def frac(f):
    """A distance as a share of the factory's span (corner to corner of all plans)."""
    return f * extent()["span"]


def income():
    """{item: made per minute} over the last 10 minutes (bin/census)."""
    try:
        stats = json.loads(CENSUS.read_text(encoding="utf-8")).get("stats") or {}
    except (OSError, ValueError):
        return {}
    return {k: (v or {}).get("made", 0) for k, v in stats.items()}


def share(item, f):
    return f * income().get(item, 0)


def main():
    e = extent(fresh=True)
    print(json.dumps({**e, "income": income()}, indent=1, default=list))
