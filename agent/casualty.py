"""Casualty breaker: a plan whose workers keep dying gets no walking builders for a while.

On 2026-12-20 between 14:54 and 15:54 the sentinel logged 202 of our characters killed, most of
them between y -400 and -1000: on the walk to the north power plans (power2-feed-north-1/2,
power2-steam-north-1/2) and at the pole lines and the coal-nw plants. Every death loses the
kit and leaves a corpse, and the foreman kept sending the next team on the same way.

The rule (docs/defense-v3.md, "死者ブレーカー"):
  - a death counts against a plan (every file in plans/, held ones too) when it lies within SITE tiles of one of the plan's
    entities (at the site) or within LANE tiles of its walk line, from the depot nearest the
    plan round the known nests (agent/safepath.py, as the builders walk) to the plan's entity
    nearest home (on the way; the first LANE_FREE
    tiles of the line, round the depots, do not count);
  - TRIP such deaths within WINDOW seconds (deaths after the plan's last trip only) trip the
    breaker: the plan gets no walking builders for BAR seconds, doubled with every trip within
    FORGET seconds of the last (BAR_MAX at most). Robots still build it: the foreman drops only
    the walking jobs, ghosts for a roboport network stay (agent/robots.prepare);
  - plans that fight for the ground (EXEMPT: bastions, defence, assault) are barred only shortly while overrun (FIGHT_*), nor a
    power-critical repair (agent/powercrit.py: a standing plan that lost part of the boilers' fuel
    or pole chain); its deaths still count and its attention item asks for the bastion;
  - a barred plan raises one attention item with the commands that end the danger: clear the
    nest (bin/assault), defend the site (bin/defense site PLAN --save), or bring robots
    (bin/robots frontier); `bin/casualty clear PLAN` lifts the bar once that is done.

The numbers below can be set in config/plan-graph.json, budget.casualty (configure()).
Deaths come from the director's log (sentinel lines "a worker died at X,Y (killer)"), the last
TAIL bytes only. No RCON.

  bin/casualty                  barred plans, why, until when
  bin/casualty deaths [MIN]     the last MIN minutes (60) of deaths: by plan, on the way or at the site, by killer
  bin/casualty clear PLAN|all   lift a bar (after the nest is cleared or the site defended)
"""
import json
import math
import re
import sys
import time
from collections import Counter

from .paths import ROOT, RUNTIME, write_atomic

LOG = RUNTIME / "logs" / "director.log"
STATE = RUNTIME / "casualty.json"
PLANS = ROOT / "plans"
DEPOTS = ROOT / "config" / "depots.json"
GRAPH = ROOT / "config" / "plan-graph.json"

WINDOW = 3600      # seconds of deaths that count
TRIP = 3           # deaths on or on the way to a plan within WINDOW that trip its breaker
SITE = 32          # tiles from a plan entity: died at the site (a biter group's aggro and a worm's range round a builder's reach)
LANE = 32          # tiles from the walk line: died on the way (safepath detours and the pathfinder's bends stay inside)
LANE_FREE = 64     # tiles of the walk line from the depot that do not count (the depots are everybody's)
BAR = 1800         # seconds of the first bar
BAR_MAX = 4 * 3600 # the longest bar
FORGET = 4 * 3600  # seconds after a trip when the next one starts again at BAR
REFRESH = 60       # seconds between two reads of the log
TAIL = 2_500_000   # bytes of the log read (about 2.5 hours on 2026-12-20)
FIGHT_TRIP = 3     # deaths at the site of a fighting plan (EXEMPT) within FIGHT_WINDOW that pause its builders
FIGHT_WINDOW = 600
FIGHT_BAR = 900
EXEMPT = ("bastion-", "fort-", "defense-", "assault-", "returns-", "robots-ring")
CELL = 64          # tiles: the grid that finds the entities near a death

DIED = re.compile(r"^(\d\d):(\d\d):(\d\d) sentinel: a worker died at (-?\d+),(-?\d+) \(([^)]*)\)")
HOME = (5, -16)    # build.SPAWN: where a walk starts when no depot is known

cache = {}


TRAINS = ("locomotive", "cargo-wagon", "fluid-wagon", "artillery-wagon")

# --- deaths ------------------------------------------------------------------------------------

def parse(lines, now):
    """[(time, x, y, killer)] of the death lines, newest last. `now` is the epoch time of the
    last line's clock (the log has only HH:MM:SS; ages wrap at midnight)."""
    lt = time.localtime(now)
    now_s = lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec
    out = []
    for line in lines:
        m = DIED.match(line)
        if not m or m[6] in TRAINS:
            continue    # run over on a track: says nothing of the plan's site (route.RAIL_COST keeps walks off rails)
        age = (now_s - (int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]))) % 86400
        out.append((now - age, int(m[4]), int(m[5]), m[6]))
    return out


def read_deaths(now=None, window=WINDOW, path=None):
    now = time.time() if now is None else now
    path = path or LOG
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - TAIL))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    return [d for d in parse(text.splitlines(), now) if now - d[0] <= window]


# --- where each plan is, and the way there -----------------------------------------------------

def _closest(a, b, p):
    """(distance from p to segment ab, distance along it from a)."""
    vx, vy = b[0] - a[0], b[1] - a[1]
    ll = vx * vx + vy * vy
    u = 0.0 if ll == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * vx + (p[1] - a[1]) * vy) / ll))
    c = (a[0] + u * vx, a[1] + u * vy)
    return math.dist(c, p), u * math.sqrt(ll)


def shape(points, depots, nests=()):
    """{cells: {cell: [points]}, lane: [points]} of one plan. The lane is the walk the builders
    take: the depot nearest the plan, the safepath waypoints round the known nests, the plan's
    entity nearest home."""
    from . import safepath
    cells = {}
    for p in points:
        cells.setdefault((math.floor(p[0] / CELL), math.floor(p[1] / CELL)), []).append(p)
    end = min(points, key=lambda p: math.dist(p, HOME))
    start = tuple(min(depots, key=lambda d: math.dist(d, end))) if depots else HOME
    return {"cells": cells, "lane": [start] + list(safepath.detour(start, end, nests) if nests else []) + [tuple(end)]}


def depot_points(path=None):
    path = path or DEPOTS
    try:
        return [tuple(d["stand"]) for d in json.loads(path.read_text(encoding="utf-8")) if d.get("stand")]
    except (OSError, ValueError, TypeError, KeyError):
        return []


def shapes(names, folder=None, depots=None, nests=None):
    """{plan: shape} of the named plans, cached by file time and the nests known."""
    folder = folder or PLANS
    from . import safepath
    depots = depot_points() if depots is None else depots
    nests = safepath.load() if nests is None else nests
    sig = hash(tuple(nests))
    got = cache.setdefault("shapes", {})
    out = {}
    for name in names:
        path = folder / f"{name}.json"
        try:
            stamp = path.stat().st_mtime
        except OSError:
            continue
        old = got.get(name)
        if not old or old[0] != (stamp, sig):
            try:
                ents = json.loads(path.read_text(encoding="utf-8")).get("entities") or []
                pts = [(float(e["x"]), float(e["y"])) for e in ents]
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                pts = []
            got[name] = old = ((stamp, sig), shape(pts, depots, nests) if pts else None)
        if old[1]:
            out[name] = old[1]
    return out


def where(death, s):
    """"site", "walk" or None: where a death at (x, y) lies for a plan of shape s."""
    x, y = death
    cx, cy = math.floor(x / CELL), math.floor(y / CELL)
    reach = math.ceil(SITE / CELL)
    for i in range(cx - reach, cx + reach + 1):
        for j in range(cy - reach, cy + reach + 1):
            for p in s["cells"].get((i, j), ()):
                if math.dist(p, (x, y)) <= SITE:
                    return "site"
    walked = 0.0
    lane = s["lane"]
    for a, b in zip(lane, lane[1:]):
        gap, along = _closest(a, b, (x, y))
        if gap <= LANE and walked + along > LANE_FREE:
            return "walk"
        walked += math.dist(a, b)
    return None


def attribute(deaths, shaped):
    """{plan: [(time, x, y, killer, "site"|"walk")]} of the deaths that lie on or on the way to each plan."""
    out = {}
    for d in deaths:
        for name, s in shaped.items():
            w = where(d[1:3], s)
            if w:
                out.setdefault(name, []).append((*d, w))
    return out


# --- the breaker -------------------------------------------------------------------------------

def bar_seconds(trips):
    return min(BAR_MAX, BAR * 2 ** max(0, trips - 1))


def update(state, hits, now):
    """Trip and release breakers. state = {"plans": {plan: {trips, tripped, until, ...}}};
    hits = attribute(...). Returns (tripped, released): lists of plan names."""
    plans = state.setdefault("plans", {})
    tripped, released = [], []
    for name, rec in list(plans.items()):
        if rec.get("until", 0) and rec["until"] <= now:
            rec["until"] = 0
            released.append(name)
        if not rec.get("until") and now - rec.get("tripped", 0) > FORGET:
            del plans[name]
    for name, ds in hits.items():
        rec = plans.get(name) or {}
        if name.startswith(EXEMPT):
            # A plan that fights for the ground is not barred for the walk there, but builders do
            # not go on feeding a site that is being overrun: FIGHT_TRIP deaths at the site within
            # FIGHT_WINDOW give the turrets FIGHT_BAR seconds to deal with the attack
            # (bastion-hit-8, 2026-12-21: 11 builders in 30 minutes, one after the other).
            new = [d for d in ds if d[4] == "site" and d[0] > rec.get("tripped", 0) and now - d[0] <= FIGHT_WINDOW]
            if rec.get("until") or len(new) < FIGHT_TRIP:
                continue
            last = max(new, key=lambda d: d[0])
            plans[name] = {"trips": 1, "tripped": now, "until": now + FIGHT_BAR, "deaths": len(new), "walk": 0,
                           "site": len(new), "by": dict(Counter(d[3] for d in new).most_common(4)),
                           "at": [last[1], last[2]]}
            tripped.append(name)
            if name in released:
                released.remove(name)
            continue
        new = [d for d in ds if d[0] > rec.get("tripped", 0) and now - d[0] <= WINDOW]
        if rec.get("until") or len(new) < TRIP:
            continue
        trips = rec.get("trips", 0) + 1
        walk = sum(1 for d in new if d[4] == "walk")
        killers = Counter(d[3] for d in new)
        last = max(new, key=lambda d: d[0])
        plans[name] = {"trips": trips, "tripped": now, "until": now + bar_seconds(trips),
                       "deaths": len(new), "walk": walk, "site": len(new) - walk,
                       "by": dict(killers.most_common(4)), "at": [last[1], last[2]]}
        tripped.append(name)
        if name in released:
            released.remove(name)
    return tripped, released


def reason(rec, now):
    left = max(0, int((rec["until"] - now) / 60))
    by = ", ".join(f"{n} {k}" for k, n in sorted(rec.get("by", {}).items(), key=lambda kv: -kv[1]))
    return (f"{rec['deaths']} workers died ({rec['walk']} on the way, {rec['site']} at the site; {by}), "
            f"no walking builders for {left} more min (trip {rec['trips']})")


def load(path=None):
    path = path or STATE
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"plans": {}}


def save(state, path=None):
    path = path or STATE
    write_atomic(path, json.dumps(state, ensure_ascii=False, indent=1) + "\n")


def every_plan(folder=None):
    """Every plan file: queued, held by config/queue-pins.json or standing (a held plan keeps its
    record, so releasing the hold does not send walkers into ground that killed them)."""
    return sorted(p.stem for p in (folder or PLANS).glob("*.json"))


TUNABLE = ("WINDOW", "TRIP", "SITE", "LANE", "LANE_FREE", "BAR", "BAR_MAX", "FORGET", "EXEMPT")


def configure(path=None):
    """The operator's numbers: config/plan-graph.json budget.casualty {TRIP: 3, BAR: 1800, ...}
    (keys of TUNABLE, case ignored) replace the defaults above."""
    path = path or GRAPH
    try:
        got = (json.loads(path.read_text(encoding="utf-8")).get("budget") or {}).get("casualty") or {}
    except (OSError, ValueError, AttributeError):
        return {}
    done = {}
    for k, v in got.items():
        k = k.upper()
        if k in TUNABLE:
            v = tuple(v) if k == "EXEMPT" else float(v)
            if globals()[k] != v:
                globals()[k] = done[k] = v
    return done


def tick(now=None, log=print, path=None):
    """The director's pass: every REFRESH seconds read the deaths, trip and release, write
    runtime/casualty.json and the attention item. Cheap: no RCON."""
    now = time.time() if now is None else now
    if now < cache.get("next", 0):
        return cache.get("state") or load(path)
    cache["next"] = now + REFRESH
    changed = configure()
    if changed:
        log(f"casualty: config/plan-graph.json budget.casualty sets {changed}")
    state = load(path)
    hits = attribute(read_deaths(now), shapes(every_plan()))
    tripped, released = update(state, hits, now)
    state["updated"] = int(now)
    for name in tripped:
        log(f"casualty: {name} tripped: {reason(state['plans'][name], now)}")
    for name in released:
        log(f"casualty: {name} released: walking builders go again (bin/casualty deaths to watch)")
    if tripped or released or "state" not in cache:
        try:
            save(state, path)
        except OSError:
            pass
    cache["state"] = state
    notify(state, now)
    return state


def power_exempt(name):
    """A standing plan that has lost a piece of the boilers' fuel or pole chain (agent/powercrit.py)
    is not barred: a dark coal mine costs the whole base its power, more than the workers lost on
    the way (2026-12-20: coal-nw-mine barred, 5 of 54 MW used). Its bastion is the lasting answer."""
    try:
        from . import powercrit
        return name in powercrit.broken()
    except Exception:
        return False


def barred(name, now=None, state=None):
    """Why the plan gets no walking builders now, or None."""
    now = time.time() if now is None else now
    state = state if state is not None else (cache.get("state") or load())
    rec = (state.get("plans") or {}).get(name)
    if rec and rec.get("until", 0) > now:
        if power_exempt(name):
            return None
        return "casualty breaker: " + reason(rec, now)
    return None


def no_walkers(jobs):
    """The jobs of a team without the walking builders: only robot ghosts (jobs with no commands) stay."""
    return [j for j in jobs if not j[2]]


def out_of_reach(plan, jobs, grid):
    """The team's jobs without the walking builders whose pieces stand within a worm's reach of a
    nest the map knows (robots.ENEMY_REACH of a spawner or worm in world.db): (jobs, pieces cut,
    one such spot). The breaker above trips after the deaths; this keeps the walk from starting
    (2026-12-21: 30 workers an hour, among them power2-uranium-mine's under medium worms)."""
    from . import robots
    ents = plan.get("entities") or [] if isinstance(plan, dict) else []
    keep, cut, at = [], 0, None
    for job in jobs:
        todo, _, cmds = job
        bad = None
        if cmds:
            for i in todo:
                e = ents[i] if isinstance(i, int) and i < len(ents) else i if isinstance(i, dict) else None
                if e and robots.unsafe((e["x"], e["y"]), grid):
                    bad = (round(e["x"]), round(e["y"]))
                    break
        if bad:
            cut, at = cut + len(todo), at or bad
        else:
            keep.append(job)
    return keep, cut, at


def notify(state, now):
    from . import attention
    bars = {n: r for n, r in (state.get("plans") or {}).items() if r.get("until", 0) > now}
    if not bars:
        attention.clear("director", "casualty")
        return
    worst = max(bars, key=lambda n: bars[n]["deaths"])
    x, y = bars[worst]["at"]
    text = (f"{len(bars)} plans get no walking builders, their workers died: "
            + ", ".join(f"{n} ({r['deaths']}, {r['walk']} on the way)" for n, r in sorted(bars.items(), key=lambda kv: -kv[1]["deaths"])[:5]))
    command = (f"bin/assault order {x},{y}   # clear the nest; or bin/defense site {worst} --save; or bin/robots frontier;"
               f" then bin/casualty clear {worst}")
    attention.note("director", "casualty", text, command)


# --- the command -------------------------------------------------------------------------------

def show_deaths(minutes):
    now = time.time()
    deaths = read_deaths(now, minutes * 60)
    hits = attribute(deaths, shapes(every_plan()))
    counted = set()
    print(f"{len(deaths)} deaths in the last {minutes} min; killers: "
          + ", ".join(f"{k} {n}" for k, n in Counter(d[3] for d in deaths).most_common()))
    print(f"{'plan':28} {'deaths':>6} {'way':>4} {'site':>4}  killers")
    for name, ds in sorted(hits.items(), key=lambda kv: -len(kv[1])):
        counted.update(d[:3] for d in ds)
        walk = sum(1 for d in ds if d[4] == "walk")
        by = ", ".join(f"{k} {n}" for k, n in Counter(d[3] for d in ds).most_common(3))
        print(f"{name:28} {len(ds):6d} {walk:4d} {len(ds) - walk:4d}  {by}" + ("  (exempt)" if name.startswith(EXEMPT) else ""))
    rest = [d for d in deaths if d[:3] not in counted]
    if rest:
        cells = Counter((d[1] // 100 * 100, d[2] // 100 * 100) for d in rest)
        print(f"{len(rest)} near no plan (100-tile cells): "
              + ", ".join(f"{x},{y}: {n}" for (x, y), n in cells.most_common(8)))


def main():
    args = sys.argv[1:]
    cmd = args[0] if args else "status"
    now = time.time()
    if cmd == "status":
        state = load()
        bars = {n: r for n, r in (state.get("plans") or {}).items() if r.get("until", 0) > now}
        if not bars:
            print("no plan is barred (bin/casualty deaths shows where workers died)")
        for name, rec in sorted(bars.items(), key=lambda kv: -kv[1]["deaths"]):
            print(f"{name:28} {reason(rec, now)}; last at {rec['at'][0]},{rec['at'][1]}"
              + ("  [power-critical repair: walkers go anyway]" if power_exempt(name) else ""))
    elif cmd == "deaths":
        show_deaths(int(args[1]) if len(args) > 1 else 60)
    elif cmd == "clear" and len(args) > 1:
        state = load()
        plans = state.setdefault("plans", {})
        for name in (list(plans) if args[1] == "all" else args[1:]):
            if plans.get(name, {}).get("until", 0) > now:
                plans[name]["until"] = 0   # tripped stays: the deaths before now do not trip it again
                print(f"{name}: released")
            else:
                print(f"{name}: not barred")
        save(state)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
