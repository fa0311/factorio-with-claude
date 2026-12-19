"""Land clearing: crews fell trees, mine rocks and take the neutral crash-site wreckage off the
ground the queued plans will stand on, ahead of the builders (docs/clearing.md).

  bin/clearing run       the supervisor (own tmux window `clearing`; resumes from runtime/clearing.json)
  bin/clearing status    what it is doing: crew, governor, cleared tiles per minute
  bin/clearing plan [N]  the next N chunks of work, nearest to the queue head first (reads files only)

Every ROUND seconds (the UPS window: game ticks over 20 s of wall-clock time):
  1. the plans: config/build-queue.json in order, unbuilt plans first, then unqueued plan
     files that are not built (v2 cells as they appear), then the built queued plans (their
     walkways); every entity box of a plan, and the corridor from the nearest depot (or home)
     to the plan;
  2. the obstacles (runtime/world.db: trees, rocks, neutral wreckage the crew's `fell` takes)
     on a box (band "on"), within tidy.WALKWAY (trees) / tidy.ROCKS (rocks, wreckage) of one
     ("around"), or that close to the corridor ("corridor"). Nothing within the explore
     agent's nest danger radius (runtime/explore.json nest_r) of a known nest
     (runtime/explore-danger.json);
  3. the work is cut into game chunks (32 x 32); a chunk with something to clear wants one
     worker (the crew is a share of the area to clear). The governor sets how many may be out:
     it grows by the UPS headroom's share of the crew ((ups - UPS_MIN) / (60 - UPS_MIN)) and
     shrinks by the deficit's share when the server falls below UPS_MIN (the director's
     threshold) or the director's builders are held by server health (builders come first);
  4. a worker per chunk, the chunk nearest to the queue head first: it walks to a stop, fells
     everything within its reach from there, picks up what dropped, and before its inventory
     can overflow (character main inventory, yields read from the game) hands in: stone into
     the stone depot chests and the brick furnaces, wood into a wood depot or the return
     chests (agent/handin.route), then `leave` with empty hands. What it cannot hand in, the
     director takes home (director.way_home);
  5. when a worker is gone the targets of its chunk are checked in the game (exact positions,
     one small query) and counted; what still stands goes back to the work list (twice at
     most, then it is skipped as unreachable).

Only crew workers act, and only on neutral trees, rocks and wreckage (crew.lua `fell` searches
force "neutral"). RCON calls are bounded: a tick, the crew status, positions to check, spawns.
"""
import copy
import json
import math
import sys
import time
from collections import Counter, defaultdict

from .paths import ROOT, RUNTIME, write_atomic

STATE = RUNTIME / "clearing.json"
LOG = RUNTIME / "logs" / "clearing.log"
QUEUE = ROOT / "config" / "build-queue.json"
PLANS = ROOT / "plans"
DEPOTS = ROOT / "config" / "depots.json"
DANGER = RUNTIME / "explore-danger.json"
EXPLORE = RUNTIME / "explore.json"
FOREMAN = RUNTIME / "foreman.json"
CREW_LUA = ROOT / "lua" / "modules" / "crew.lua"

ROUND = 20.0          # seconds: the UPS window the user named (game.tick delta over 20 s)
NOMINAL_UPS = 60.0    # the game's own update rate (game physics)
CH = 32               # a game chunk
WALK_R = 2            # a worker stops this close to its stop (crew.lua walk radius)
RETRIES = 2           # a target still standing after this many visits is left alone (unreachable)
HOME = (5, -16)       # build.SPAWN: where every worker appears
SUSTAIN = 60.0        # seconds below UPS_MIN before workers already out are called back

# Real Japanese given names. Whatever another pool uses (builders, helpers, scouts, gang,
# garrison, assault, arsenal, haulers, rescue, runners, the roster) is taken out at run time.
NAMES = ["ことは", "ことね", "ことみ", "みおり", "しおり", "かおり", "さおり", "いおり", "ひより", "ひかり",
         "ゆかり", "えみり", "あまね", "かなで", "しずか", "みなみ", "あすか", "はるか", "ほたる", "つばさ",
         "すずね", "かのん", "りおん", "しおん", "まどか", "ちさと", "みさき", "あさひ", "まなみ", "るり",
         "さら", "ゆめ", "みゆ", "あみ", "えま", "りな", "せな", "ゆな", "ここね", "ねね",
         "のあ", "ひまり", "ゆいか", "みずき", "なつめ", "こはる", "ちなつ", "あおば", "わかば", "ふたば",
         "みのり", "ゆずき", "さつき", "やよい", "うづき", "はづき", "きらら", "ありさ", "まりあ", "あんず",
         "もえ", "かすみ", "あやね", "みゆき", "さよ", "ちあき", "ちひろ", "まひろ", "なぎさ", "みこと",
         "あかね", "あおい", "ひなた", "ゆうな", "りん", "かりん", "すず", "さあや", "まゆ", "ともか",
         "あいり", "えりか", "かれん", "さき", "ちか", "なお", "ひとみ", "まき", "みほ", "ゆうき",
         "れいな", "わか", "あゆみ", "いずみ", "くみ", "けい", "さとみ", "しほ", "せり", "たまき",
         "ちづる", "つかさ", "なずな", "のぞみ", "はな", "ふうか", "ほまれ", "まいか", "みちる", "めぐみ",
         "やすこ", "ゆりえ", "よしの", "らん", "りょうこ", "るか", "れんげ", "ろみ", "いちか", "うらら"]


def log(text):
    line = time.strftime("%H:%M:%S ") + text
    print(line, flush=True)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def key_of(name, x, y):
    return f"{name}@{x:.2f},{y:.2f}"


def chunk_of(x, y):
    return (math.floor(x / CH), math.floor(y / CH))


# --- rules -----------------------------------------------------------------------------------

def limits():
    """How close an obstacle counts as in the way: tidy's walkway rules (trees / rocks, wreckage)."""
    from . import tidy
    return tidy.WALKWAY, tidy.ROCKS


def nest_radius(path=EXPLORE):
    """The explore agent's danger radius around a nest (it may raise it; never below its minimum)."""
    from . import explore
    try:
        r = json.loads(path.read_text(encoding="utf-8")).get("nest_r")
    except (OSError, ValueError):
        r = None
    return max(explore.NEST_R_MIN, float(r or explore.NEST_R))


def nests(path=DANGER):
    try:
        return [(n["x"], n["y"]) for n in json.loads(path.read_text(encoding="utf-8")).get("nests", [])]
    except (OSError, ValueError, KeyError, TypeError):
        return None   # unknown: nobody is sent (see run)


class Danger:
    """Points within `radius` of a nest. A grid of chunks keeps the look-up cheap."""

    def __init__(self, points, radius):
        self.radius = radius
        self.cells = defaultdict(list)
        span = int(radius // CH) + 1
        for x, y in points:
            cx, cy = chunk_of(x, y)
            for i in range(cx - span, cx + span + 1):
                for j in range(cy - span, cy + span + 1):
                    self.cells[(i, j)].append((x, y))

    def near(self, x, y):
        return any(math.dist(p, (x, y)) <= self.radius for p in self.cells.get(chunk_of(x, y), ()))

    def crosses(self, a, b):
        """True when the straight way from a to b passes within the radius of a nest."""
        n = max(1, math.ceil(math.dist(a, b) / (CH / 2)))
        return any(self.near(a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n) for i in range(n + 1))


def governor(ups, active, cap, want, throttled=False, ups_min=None):
    """How many clearing workers may be out after this measurement.
    Headroom above UPS_MIN grows the crew by that share of itself ((ups - min) / (60 - min) of
    the crew, at least one); a deficit (or builders held by server health) shrinks it by the
    deficit's share. Never above what the work wants."""
    if ups_min is None:
        from . import director
        ups_min = director.UPS_MIN
    if ups is None:
        return min(cap, want)
    scale = NOMINAL_UPS - ups_min
    if ups < ups_min:
        share = min(1.0, (ups_min - ups) / scale)
        return max(0, min(want, active - max(1 if active else 0, math.floor(active * share))))
    if throttled:
        return min(want, active)
    share = (ups - ups_min) / scale
    grow = max(1, math.floor(active * share)) if share > 0 else 0
    return max(0, min(want, active + grow))


def director_min():
    from . import director
    return director.UPS_MIN


def name_pool(taken):
    return [n for n in NAMES if n not in taken]


def taken_names(status=(), roster=()):
    """Every name another tool may use, so a clearing worker never takes one of theirs."""
    taken = set(status) | set(roster) | {"Claude"}
    for module, fields in (("build", ("NAMES", "HELPERS")), ("quartermaster", ("HAULERS",)),
                           ("assault", ("NAMES", "WAVE_NAMES")), ("sentinel", ("RESCUE",)),
                           ("rocket", ("RUNNERS",)), ("cameraman", ("RESCUE", "ASSAULT"))):
        try:
            m = __import__(f"agent.{module}", fromlist=["x"])
            for f in fields:
                taken |= set(getattr(m, f, ()))
        except Exception as problem:   # being edited: its names are unknown for now, take no risk
            log(f"names: agent.{module} does not load ({type(problem).__name__})")
            return None
    for module in ("explore", "gang", "garrison", "arsenal"):
        try:
            m = __import__(f"agent.{module}", fromlist=["x"])
            taken |= {a + b for a in m.A for b in m.B}
        except Exception as problem:
            log(f"names: agent.{module} does not load ({type(problem).__name__})")
            return None
    return taken


# --- the plans and their ground --------------------------------------------------------------

def read_plans(queue, plan_dir=PLANS):
    """{name: entities} of every plan file directly in plans/ (rail test plans are in a folder)."""
    out = {}
    for path in sorted(plan_dir.glob("*.json")):
        try:
            out[path.stem] = json.loads(path.read_text(encoding="utf-8")).get("entities") or []
        except (OSError, ValueError):
            continue   # being written; next round
    return out


def built_share(entities, ours):
    """Share of a plan's entities that stand (a spot taken by any entity of ours counts)."""
    if not entities:
        return 1.0
    return sum(1 for e in entities if (round(e["x"] * 2), round(e["y"] * 2)) in ours) / len(entities)


def ranked(queue, plans, ours):
    """[(rank, name)]: unbuilt queued plans in queue order, then unbuilt unqueued plans, then
    the built queued ones (the walkways around what stands)."""
    out, pos = [], {n: i for i, n in enumerate(queue)}
    n = len(queue)
    for name, ents in plans.items():
        done = built_share(ents, ours) >= 1.0
        if name in pos:
            out.append(((2 * n + pos[name]) if done else pos[name], name))
        elif not done:
            out.append((n + len(out), name))
    out.sort()
    return out


def box_of(e, boxes):
    b = boxes.get(e.get("entity") or e["item"]) or boxes.get(e["item"]) or [-0.4, -0.4, 0.4, 0.4]
    x1, y1, x2, y2 = b
    if e.get("dir") in ("east", "west") and abs((x2 - x1) - (y2 - y1)) > 0.01:
        x1, y1, x2, y2 = y1, x1, y2, x2
    return (e["x"] + x1, e["y"] + y1, e["x"] + x2, e["y"] + y2)


def gap(a, b):
    """Distance between two boxes (x1, y1, x2, y2); 0 when they touch or overlap."""
    dx = max(a[0] - b[2], 0, b[0] - a[2])
    dy = max(a[1] - b[3], 0, b[1] - a[3])
    return math.hypot(dx, dy)


def seg_dist(p, a, b):
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    t = 0.0 if dx == dy == 0 else max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / (dx * dx + dy * dy)))
    return math.dist(p, (ax + t * dx, ay + t * dy))


def corridor(ents, depots, home=HOME):
    """The straight way a builder walks to the plan: from the depot stand nearest to the plan
    (or home) to the plan's entity nearest to that start."""
    if not ents:
        return None
    cx = sum(e["x"] for e in ents) / len(ents)
    cy = sum(e["y"] for e in ents) / len(ents)
    starts = [tuple(d["stand"]) for d in depots if d.get("stand")] + [home]
    a = min(starts, key=lambda s: math.dist(s, (cx, cy)))
    b = min(((e["x"], e["y"]) for e in ents), key=lambda p: math.dist(p, a))
    return a, b


def work(ranks, plans, obstacles, boxes, depots, danger, limits_=None):
    """{key: target} of the obstacles in the way of the ranked plans. A target is
    {name, type, x, y, box, rank, band}; band 0 on a box, 1 around it, 2 on the corridor."""
    tree_lim, rock_lim = limits_ or limits()
    far = max(tree_lim, rock_lim)
    cells = defaultdict(list)
    for o in obstacles:
        cells[chunk_of(o["x"], o["y"])].append(o)

    def near_cells(b):
        for i in range(math.floor((b[0] - far) / CH), math.floor((b[2] + far) / CH) + 1):
            for j in range(math.floor((b[1] - far) / CH), math.floor((b[3] + far) / CH) + 1):
                yield from cells.get((i, j), ())

    out = {}

    def offer(o, rank, band):
        k = key_of(o["name"], o["x"], o["y"])
        if danger is not None and danger.near(o["x"], o["y"]):
            return
        old = out.get(k)
        if old is None or (rank, band) < (old["rank"], old["band"]):
            out[k] = dict(o, rank=rank, band=band)

    for rank, name in ranks:
        ents = plans.get(name) or []
        for e in ents:
            b = box_of(e, boxes)
            for o in near_cells(b):
                g = gap(b, o["box"])
                lim = tree_lim if o["type"] == "tree" else rock_lim
                if g <= 0:
                    offer(o, rank, 0)
                elif g <= lim:
                    offer(o, rank, 1)
        way = corridor(ents, depots)
        if way:
            a, b = way
            n = max(1, math.ceil(math.dist(a, b) / CH))
            seen = set()
            for s in range(n + 1):
                p = (a[0] + (b[0] - a[0]) * s / n, a[1] + (b[1] - a[1]) * s / n)
                c = chunk_of(*p)
                for i in range(c[0] - 1, c[0] + 2):
                    for j in range(c[1] - 1, c[1] + 2):
                        if (i, j) in seen:
                            continue
                        seen.add((i, j))
                        for o in cells.get((i, j), ()):
                            lim = tree_lim if o["type"] == "tree" else rock_lim
                            if seg_dist((o["x"], o["y"]), a, b) <= lim + 0.5:
                                offer(o, rank, 2)
    return out


def zone_tiles(chunk, ranks, plans, boxes, depots, limit):
    """Tiles of one chunk that lie on or within `limit` of a ranked plan's boxes or corridor:
    the ground the clearing frees there (for the tiles-per-minute count)."""
    x0, y0 = chunk[0] * CH, chunk[1] * CH
    area = (x0 - limit, y0 - limit, x0 + CH + limit, y0 + CH + limit)
    tiles = set()
    for _, name in ranks:
        ents = plans.get(name) or []
        for e in ents:
            b = box_of(e, boxes)
            if gap(b, area) > 0:
                continue
            for x in range(max(x0, math.floor(b[0] - limit)), min(x0 + CH, math.ceil(b[2] + limit))):
                for y in range(max(y0, math.floor(b[1] - limit)), min(y0 + CH, math.ceil(b[3] + limit))):
                    tiles.add((x, y))
        way = corridor(ents, depots)
        if way and seg_dist((x0 + CH / 2, y0 + CH / 2), *way) <= CH:
            for x in range(x0, x0 + CH):
                for y in range(y0, y0 + CH):
                    if seg_dist((x + 0.5, y + 0.5), *way) <= limit + 0.5:
                        tiles.add((x, y))
    return len(tiles)


def chunks(targets, skip=()):
    """[(priority, chunk, [targets])], most urgent first: the lowest plan rank in the chunk,
    then the band, then how much is there (more first)."""
    by = defaultdict(list)
    for t in targets.values():
        c = chunk_of(t["x"], t["y"])
        if c not in skip:
            by[c].append(t)
    out = []
    for c, ts in by.items():
        out.append(((min(t["rank"] for t in ts), min(t["band"] for t in ts), -len(ts)), c, ts))
    out.sort(key=lambda r: r[0])
    return out


def group(work_chunks):
    """Join small chunks to their neighbours of the same plan, so that nobody walks out for one
    tree: a job grows by adjacent chunks (8-neighbours) until it holds as many obstacles as the
    average chunk of the work. [(priority, [chunks], targets)], most urgent first."""
    if not work_chunks:
        return []
    quota = sum(len(ts) for _, _, ts in work_chunks) / len(work_chunks)
    index = {c: (p, ts) for p, c, ts in work_chunks}
    used, out = set(), []
    for prio, c, ts in work_chunks:
        if c in used:
            continue
        used.add(c)
        cs, all_ts = [c], list(ts)
        frontier = [c]
        while len(all_ts) < quota and frontier:
            here = frontier.pop(0)
            for n in sorted(((here[0] + i, here[1] + j) for i in (-1, 0, 1) for j in (-1, 0, 1)),
                            key=lambda n: -len(index.get(n, (0, ()))[1])):
                if n in used or n not in index or index[n][0][0] != prio[0]:
                    continue
                used.add(n)
                cs.append(n)
                all_ts += index[n][1]
                frontier.append(n)
                if len(all_ts) >= quota:
                    break
        out.append((prio, cs, all_ts))
    return out


# --- a worker's job --------------------------------------------------------------------------

def tour(points, start):
    rest, at, out = list(points), start, []
    while rest:
        rest.sort(key=lambda t: math.dist(at, (t["x"], t["y"])))
        at_t = rest.pop(0)
        out.append(at_t)
        at = (at_t["x"], at_t["y"])
    return out


def stops(targets, start, reach):
    """Group the targets into stops: the worker walks to within WALK_R of a stop and fells
    everything within reach from wherever it stands. [(x, y, [targets])]"""
    r = reach - WALK_R - 1
    out = []
    for t in tour(targets, start):
        for s in out[-3:]:
            if math.dist((s[0], s[1]), (t["x"], t["y"])) <= r:
                s[2].append(t)
                break
        else:
            out.append((t["x"], t["y"], [t]))
    return out


def stacks(items, stack_size):
    return sum(math.ceil(n / stack_size.get(i, 50)) for i, n in items.items() if n > 0)


def job(targets, start, info, hand_in):
    """Commands for one worker: stops with fell and pickup, a hand-in before the inventory can
    overflow (info: reach, slots, yields {name: {item: max}}, stack {item: size}), the last
    hand-in and leave. `hand_in(pos, items)` -> (commands, left over). Returns (commands,
    targets in the job): a trip whose load has no place stops the job there."""
    reach, slots = info["reach"], info["slots"]
    yields, stack = info["yields"], info["stack"]
    biggest = max((stacks(yields.get(t["name"], {}), stack) for t in targets), default=1)
    room = max(1, slots - biggest)
    cmds, taken, load, trip = [], [], Counter(), []
    pos = start

    def close(final):
        nonlocal load, trip
        if not trip:
            return True
        out, left = hand_in(pos, dict(load))
        if left:
            return False
        cmds.extend(trip_cmds)
        cmds.extend(out)
        taken.extend(trip)
        load, trip = Counter(), []
        return True

    trip_cmds = []
    for x, y, ts in stops(targets, start, reach):
        more = Counter(load)
        for t in ts:
            more.update(yields.get(t["name"], {}))
        if trip and stacks(more, stack) > room:
            if not close(False):
                trip_cmds = []
                break
            trip_cmds = []
            more = Counter()
            for t in ts:
                more.update(yields.get(t["name"], {}))
        trip_cmds.append({"type": "walk", "x": x, "y": y, "radius": WALK_R})
        for t in ts:
            # a no-op when the target is in reach; otherwise (pushed off, fled from biters) it
            # steps closer instead of failing the whole job with "too far"
            trip_cmds.append({"type": "walk", "x": t["x"], "y": t["y"], "radius": reach - 1})
            trip_cmds.append({"type": "fell", "x": t["x"], "y": t["y"]})
        # what overflowed lies at the worker's feet (only that: ore spilled by drills is not ours to carry)
        trip_cmds.append({"type": "pickup", "x": x, "y": y, "radius": WALK_R + 1})
        load, pos = more, (x, y)
        trip.extend(ts)
    else:
        close(True)
    if cmds:
        cmds.append({"type": "leave"})
    return cmds, taken


def projected_hand_in(depots, room, ovens):
    """hand_in(pos, items) for job(): stone first into the depot chests marked for stone, the
    rest by agent/handin.route (stone into the brick furnaces, wood into a wood depot or the
    return chests, coal into furnace fuel). Reserves the room it uses."""
    from . import handin

    def hand_in(pos, items):
        items = dict(items)
        cmds = []
        trial_room = copy.deepcopy(room)
        for i, d in enumerate(depots):
            n = items.get("stone", 0)
            if n <= 0:
                break
            if d.get("item") == "stone" and trial_room[i]["fit"] > 0:
                got = min(n, trial_room[i]["fit"])
                trial_room[i]["fit"] -= got
                items["stone"] = n - got
                cmds.append({"type": "walk", "x": d["stand"][0], "y": d["stand"][1], "radius": handin.NEAR})
                cmds.append({"type": "store", "x": d["chest"][0], "y": d["chest"][1], "item": "stone", "skip": True})
        items = {k: v for k, v in items.items() if v > 0}
        more, left = handin.route(pos, items, depots, trial_room, (), [dict(o) for o in ovens])
        if left:
            return [], left
        room[:] = trial_room
        return cmds + more, {}
    return hand_in


# --- the game --------------------------------------------------------------------------------

def game_info(names):
    """Reach, main inventory size and mining speed of a character, the yields (max) of the
    obstacle kinds, and the stack sizes of what they yield. One prototype read."""
    from . import rcon
    out = rcon.lua(r'''
local c = prototypes.entity["character"]
local out = {reach = c.reach_distance, slots = c.get_inventory_size(defines.inventory.character_main),
             speed = c.mining_speed, yields = {}, stack = {}, time = {}}
for _, n in ipairs(helpers.json_to_table([==[''' + json.dumps(sorted(names)) + r''']==])) do
  local p = prototypes.entity[n]
  if p and p.mineable_properties and p.mineable_properties.products then
    local y = {}
    for _, pr in pairs(p.mineable_properties.products) do
      if pr.type == "item" then
        y[pr.name] = (y[pr.name] or 0) + (pr.amount or pr.amount_max or 1)
        out.stack[pr.name] = prototypes.item[pr.name].stack_size
      end
    end
    out.yields[n] = y
    out.time[n] = p.mineable_properties.mining_time or 1
  end
end
rcon.print(helpers.table_to_json(out))''').strip()
    got = json.loads(out)
    for k in ("yields", "stack", "time"):
        if not isinstance(got.get(k), dict):
            got[k] = {}
    for n, y in got["yields"].items():
        if not isinstance(y, dict):
            got["yields"][n] = {}
    return got


def standing(targets):
    """Which of the targets still stand: one query of exact positions (nothing is searched)."""
    from . import rcon
    alive = {}
    targets = list(targets)
    for i in range(0, len(targets), 300):
        part = targets[i:i + 300]
        payload = json.dumps([[t["x"], t["y"], t["name"]] for t in part])
        out = rcon.lua(r'''
local s, out = game.surfaces[1], {}
for i, p in ipairs(helpers.json_to_table([==[''' + payload + r''']==])) do
  out[i] = s.count_entities_filtered{position = {p[1], p[2]}, radius = 0.3, name = p[3], force = "neutral"} > 0 and 1 or 0
end
rcon.print(helpers.table_to_json(out))''').strip()
        got = json.loads(out or "[]")
        if not isinstance(got, list) or len(got) != len(part):
            raise ValueError("standing: bad answer")
        for t, v in zip(part, got):
            alive[key_of(t["name"], t["x"], t["y"])] = bool(v)
    return alive


def fell_types():
    """The kinds crew.lua `fell` takes (it searches force neutral only)."""
    src = CREW_LUA.read_text(encoding="utf-8")
    start = src.find("handlers.fell")
    body = src[start:src.find("end\n", start) + 400] if start >= 0 else ""
    kinds = ["tree", "simple-entity"]
    for k in ("simple-entity-with-owner", "container"):
        if f'"{k}"' in body:
            kinds.append(k)
    return kinds


def obstacles(box, kinds):
    """Neutral obstacles from runtime/world.db inside box (x1, y1, x2, y2): trees, rocks, and
    the crash-site wreckage of the kinds `fell` takes."""
    from . import world
    db = world.connect()
    try:
        rows = db.execute(
            "select name, type, x, y, x1, y1, x2, y2 from entity where force = 'neutral' and x >= ? and x <= ? "
            "and y >= ? and y <= ? and (type in ('tree', 'simple-entity') or (name like 'crash-site%' and type in ("
            + ",".join("?" * len(kinds)) + ")))", (box[0], box[2], box[1], box[3], *kinds)).fetchall()
    finally:
        db.close()
    return [{"name": n, "type": t, "x": x, "y": y, "box": (x1, y1, x2, y2)} for n, t, x, y, x1, y1, x2, y2 in rows]


def ours():
    from . import world
    db = world.connect()
    try:
        return {(round(x * 2), round(y * 2)) for x, y in
                db.execute("select x, y from entity where force = 'player' and type != 'character'")}
    finally:
        db.close()


def plan_boxes(plans):
    from . import tidy
    names = {e.get("entity") or e["item"] for ents in plans.values() for e in ents}
    got = tidy.protos(names)
    return {n: v["box"] for n, v in got.items() if isinstance(v, dict) and v.get("box")}


def ups_now(state, now, tick=None):
    """UPS over the last ROUND seconds (game.tick delta), or None until there is a window."""
    if tick is None:
        from . import rcon
        tick = int(rcon.lua("rcon.print(game.tick)").strip())
    mark = state.get("mark")
    ups = None
    if mark and now - mark[0] >= ROUND * 0.9:
        ups = round((tick - mark[1]) / (now - mark[0]), 1)
        state["mark"] = [now, tick]
        state["ups"] = ups
    elif not mark:
        state["mark"] = [now, tick]
    return ups


def builders_held():
    """True when the director holds its builders back for server health (they come first)."""
    try:
        f = json.loads(FOREMAN.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return str(f.get("limit") or "").startswith("server health") and time.time() - f.get("time", 0) < 120


def spawn(name, cmds, k):
    from . import crew, rcon
    out = rcon.lua(
        f'local ok = remote.call("claude", "call", "crew", "spawn", "{name}", {HOME[0] + k % 5}, {HOME[1] + 2 + k // 5 % 3}) '
        f'rcon.print(ok .. " " .. remote.call("claude", "call", "crew", "order", "{name}", '
        f'{crew._lua_value(cmds)}, false, false))').strip()
    return out == "ok ok", out


# --- state -----------------------------------------------------------------------------------

def load_state(path=STATE):
    try:
        s = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        s = {}
    s.setdefault("jobs", {})        # worker -> {chunk, keys, targets, started, tiles}
    s.setdefault("felled", {})      # target key -> time
    s.setdefault("tries", {})       # target key -> visits that left it standing
    s.setdefault("cap", 0)
    s.setdefault("cleared_tiles", 0)
    s.setdefault("felled_count", 0)
    s.setdefault("history", [])     # [time, cleared_tiles, felled_count]
    s.setdefault("started", time.time())
    return s


def save_state(s, path=STATE):
    s["history"] = s["history"][-720:]
    write_atomic(path, json.dumps(s, ensure_ascii=False) + "\n")


def rate(s, minutes=10, now=None):
    """(tiles, obstacles) cleared per minute over the last `minutes`."""
    now = time.time() if now is None else now
    h = [r for r in s["history"] if r[0] >= now - minutes * 60]
    if len(h) < 2 or h[-1][0] <= h[0][0]:
        return 0.0, 0.0
    span = (h[-1][0] - h[0][0]) / 60
    return (h[-1][1] - h[0][1]) / span, (h[-1][2] - h[0][2]) / span


def settle(s, name, alive, now):
    """A worker's job is over: count what fell, put back what stands."""
    j = s["jobs"].pop(name)
    fell = 0
    for k in j["keys"]:
        if alive.get(k):
            if not j.get("called_off"):   # called off: not a sign that it cannot be reached
                s["tries"][k] = s["tries"].get(k, 0) + 1
        else:
            s["felled"][k] = now
            s["tries"].pop(k, None)
            fell += 1
    s["felled_count"] += fell
    left = sum(1 for k in j["keys"] if alive.get(k))
    if not left:
        s["cleared_tiles"] += j.get("tiles", 0)
    return fell, left


# --- the supervisor --------------------------------------------------------------------------

class Supervisor:
    def __init__(self):
        self.s = load_state()
        self.info = None
        self.cache = {}
        self.waiting = set()   # chunks whose yield has no place yet (logged once)

    def plans(self):
        """Ranked plans, their entities and entity boxes; re-read when a file changes."""
        stamp = tuple(sorted((p.name, p.stat().st_mtime) for p in PLANS.glob("*.json"))) + \
            ((QUEUE.stat().st_mtime,) if QUEUE.exists() else ())
        if self.cache.get("stamp") != stamp or time.time() > self.cache.get("until", 0):
            queue = json.loads(QUEUE.read_text(encoding="utf-8")) if QUEUE.exists() else []
            plans = read_plans(queue)
            boxes = plan_boxes(plans)
            self.cache.update(stamp=stamp, until=time.time() + 300, queue=queue, plans=plans, boxes=boxes,
                              ranks=ranked(queue, plans, ours()))
        return self.cache["ranks"], self.cache["plans"], self.cache["boxes"]

    def targets(self):
        ranks, plans, boxes = self.plans()
        depots = json.loads(DEPOTS.read_text(encoding="utf-8"))
        pts = nests()
        if pts is None:
            raise RuntimeError("runtime/explore-danger.json unreadable: nobody is sent")
        danger = Danger(pts, nest_radius())
        xs = [e["x"] for ents in plans.values() for e in ents] + [d["stand"][0] for d in depots]
        ys = [e["y"] for ents in plans.values() for e in ents] + [d["stand"][1] for d in depots]
        far = max(limits()) + CH
        obs = obstacles((min(xs) - far, min(ys) - far, max(xs) + far, max(ys) + far), fell_types())
        found = work(ranks, plans, obs, boxes, depots, danger)
        # the way there from home must keep clear of the nests too
        ways = {}
        for k in list(found):
            c = chunk_of(found[k]["x"], found[k]["y"])
            if c not in ways:
                ways[c] = danger.crosses(HOME, ((c[0] + 0.5) * CH, (c[1] + 0.5) * CH))
            if ways[c]:
                del found[k]
        live = set(found)
        # felled targets that world.db no longer lists are forgotten (the scan caught up)
        for k in [k for k in self.s["felled"] if k not in live]:
            del self.s["felled"][k]
        for k in [k for k in self.s["tries"] if k not in live]:
            del self.s["tries"][k]
        todo = {k: t for k, t in found.items()
                if k not in self.s["felled"] and self.s["tries"].get(k, 0) < RETRIES}
        return todo, ranks, plans, boxes, depots

    def step(self):
        from . import crew
        now = time.time()
        s = self.s
        status = crew.status()
        ups = ups_now(s, now)
        # 1. jobs that are over
        over = [n for n, j in s["jobs"].items()
                if n not in status or status[n].get("error") or not (status[n].get("doing") or status[n].get("queued"))]
        if over:
            keys = [t for n in over for t in s["jobs"][n]["targets"]]
            alive = standing(keys)
            for n in over:
                err = (status.get(n) or {}).get("error")
                fell, left = settle(s, n, alive, now)
                log(f"{n} done: {fell} felled, {left} still stand" + (f" (stopped: {err})" if err else ""))
        if ups is None:
            save_state(s)
            return
        # 2. the work
        todo, ranks, plans, boxes, depots = self.targets()
        busy = {tuple(c) for j in s["jobs"].values() for c in j.get("chunks") or [j["chunk"]]}
        work_chunks = group(chunks(todo, skip=busy))
        want = len(work_chunks) + len(s["jobs"])
        active = len(s["jobs"])
        held = builders_held()
        cap = governor(ups, active, s["cap"], want, held)
        if cap != s["cap"]:
            log(f"crew limit {s['cap']} -> {cap} ({ups:g} UPS" + (", builders held" if held else "") +
                f", {want} chunks want a worker)")
        s["cap"] = cap
        # 3. too many out: below UPS_MIN nobody new goes out at once; when the next window is
        #    stays low for SUSTAIN seconds, the last ones (lowest priority) stop and the director
        #    takes them home (one 20 s window is noisy: a worker called back wastes its walk)
        s["low"] = s.get("low", 0) + 1 if ups < director_min() else 0
        if active > cap and s["low"] * ROUND >= SUSTAIN:
            order = sorted(s["jobs"].items(), key=lambda kv: kv[1].get("priority", [0]), reverse=True)
            for n, _ in order[:active - cap]:
                crew.order(n, [], True)
                s["jobs"][n]["called_off"] = True
                log(f"{n} called off (server health)")
        # 4. new workers for the most urgent chunks
        room = cap - active
        if room > 0 and work_chunks:
            roster = json.loads((ROOT / "config" / "roster.json").read_text(encoding="utf-8"))
            taken = taken_names(status, roster)
            if taken is None:
                return save_state(s)
            free = name_pool(taken | set(s["jobs"]))
            if self.info is None or not set(t["name"] for t in todo.values()) <= set(self.info["yields"]):
                self.info = game_info({t["name"] for t in todo.values()} | set((self.info or {}).get("yields", {})))
            from . import handin
            hroom = handin.room(depots, now, fresh=True)
            hand_in = projected_hand_in(depots, hroom, handin.ovens(now))
            limit = max(limits())
            sent = 0
            for prio, cs, ts in work_chunks:
                if sent >= room or not free:
                    break
                c = cs[0]
                alive = standing(ts)
                for t in ts:
                    if not alive.get(key_of(t["name"], t["x"], t["y"]), True):
                        s["felled"][key_of(t["name"], t["x"], t["y"])] = now   # gone since the last scan
                ts = [t for t in ts if alive.get(key_of(t["name"], t["x"], t["y"]))]
                if not ts:
                    continue
                cmds, inside = job(ts, HOME, self.info, hand_in)
                if not cmds and any(t["type"] != "tree" for t in ts):
                    ts = [t for t in ts if t["type"] == "tree"]   # no room for stone: the trees alone
                    cmds, inside = job(ts, HOME, self.info, hand_in) if ts else ([], [])
                if not cmds:
                    if tuple(c) not in self.waiting:
                        log(f"chunk {c}: nothing has room for what it yields (stone: brick line full?); waiting")
                    self.waiting.add(tuple(c))
                    continue
                self.waiting.discard(tuple(c))
                name = free.pop(0)
                ok, out = spawn(name, cmds, sent)
                if not ok:
                    log(f"could not start {name}: {out}")
                    break
                tiles = sum(zone_tiles(k, ranks, plans, boxes, depots, limit) for k in cs) \
                    if len(inside) == len(ts) else 0
                s["jobs"][name] = {"chunk": list(c), "chunks": [list(k) for k in cs], "priority": list(prio),
                                   "started": now, "tiles": tiles,
                                   "keys": [key_of(t["name"], t["x"], t["y"]) for t in inside],
                                   "targets": [{"name": t["name"], "x": t["x"], "y": t["y"]} for t in inside]}
                sent += 1
                plan = next((n for r, n in ranks if r == prio[0]), "?")
                log(f"{name} out: chunk {c[0]},{c[1]}" + (f" +{len(cs) - 1}" if len(cs) > 1 else "") + f" for {plan} ({len(inside)} of {len(ts)} obstacles, "
                    f"{('on', 'around', 'corridor')[prio[1]]})")
        s["history"].append([now, s["cleared_tiles"], s["felled_count"]])
        s["last"] = {"time": now, "ups": ups, "cap": cap, "out": len(s["jobs"]), "want": want,
                     "pending": len(todo), "held": held,
                     "bands": dict(Counter(("on", "around", "corridor")[t["band"]] for t in todo.values()))}
        save_state(s)

    def run(self):
        log(f"clearing: resuming with {len(self.s['jobs'])} workers out")
        while True:
            t0 = time.time()
            try:
                self.step()
            except Exception as problem:   # keep going; the next round tries again
                log(f"clearing: {type(problem).__name__}: {problem}")
            time.sleep(max(1.0, ROUND - (time.time() - t0)))


def status_text(s=None):
    s = s or load_state()
    last = s.get("last") or {}
    tiles, felled = rate(s)
    lines = [f"clearing: {last.get('out', 0)} workers out (limit {last.get('cap', 0)}, {last.get('want', 0)} chunks want one), "
             f"{last.get('ups')} UPS" + (" builders held" if last.get("held") else ""),
             f"  pending {last.get('pending', 0)} obstacles {last.get('bands', {})}",
             f"  cleared {s['cleared_tiles']} tiles, {s['felled_count']} obstacles in all; "
             f"last 10 min {tiles:.0f} tiles/min, {felled:.0f} obstacles/min"]
    for n, j in sorted(s["jobs"].items(), key=lambda kv: kv[1]["started"]):
        lines.append(f"  {n}: chunk {j['chunk'][0]},{j['chunk'][1]} {len(j['keys'])} obstacles, "
                     f"{(time.time() - j['started']) / 60:.0f} min")
    return "\n".join(lines)


def main():
    args = sys.argv[1:]
    if args[:1] == ["run"]:
        Supervisor().run()
    elif args[:1] == ["plan"]:
        sup = Supervisor()
        todo, ranks, *_ = sup.targets()
        rank_name = dict(ranks)
        for prio, c, ts in chunks(todo)[:int(args[1]) if len(args) > 1 else 20]:
            kinds = Counter(t["type"] for t in ts)
            print(f"chunk {c[0]:4},{c[1]:4}  {rank_name.get(prio[0], '?'):28} "
                  f"{('on', 'around', 'corridor')[prio[1]]:8} {dict(kinds)}")
        print(f"{len(todo)} obstacles in {len(chunks(todo))} chunks")
    else:
        print(status_text())


if __name__ == "__main__":
    main()
