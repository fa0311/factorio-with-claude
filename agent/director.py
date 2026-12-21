"""Keep the crew staffed and working without anyone watching.

Runs as a long-lived process (a tmux window started by bin/up). Every second it:
  - re-reads config/roster.json when it changes and hands out any edited job;
  - respawns any rostered worker that is missing and hands it its standing job;
  - re-issues a job that stopped on an error;
  - sends home any worker that is off the roster and idle, after it stores its items;
  - builds every plan the scheduler gives builders (schedule.allocation), several at a time,
    as fast as the depots can pay for them (see build.py); config/build-queue.json is only the
    scheduler's published order (autopilot.py; hand edits go in config/queue-pins.json);
  - keeps the research queue full (see techplan.py);
  - keeps the ammo haulers' loops in step with the turrets (see quartermaster.py);
  - keeps the local database of the game fresh (see world.py);
  - points the streamed player's remote view at whoever is building (lua/modules/camera.lua);
  - reacts to losses the moment the game reports them (sentinel.py): rebuilds, guard turrets,
    fuel for dry boilers, with two reserved workers;
  - logs deaths and enemy sightings to runtime/logs/director.log.

Per-tick reactions (shooting back, running from enemies) live in lua/modules/crew.lua;
this process only handles what can wait a second.

  bin/director          run the loop
  bin/director once     do a single pass and print what it did
"""
import json
import math
import re
import sys
import time

from . import crew
from . import route
from .paths import ROOT, RUNTIME, write_atomic

ROSTER = ROOT / "config" / "roster.json"
# Sizes are proportions, not fixed counts (the user's rule of 2026-12-19): the crew is as
# large as the builder names allow and the server keeps up with (crew_size); a plan gets a
# share of it; as many plans are built at once as the depots pay for.
HOLD = 90         # seconds a team's depot takes stay reserved (until it has fetched them)
PINS = ROOT / "config" / "queue-pins.json"   # "builder": "robots" hands plans to agent/robots.py
LOG = RUNTIME / "logs" / "director.log"
RESPAWN_DELAY = 20  # seconds a worker stays gone before being replaced
SAFE_DISTANCE = 45  # physics: do not respawn into a fight (beyond a biter group's aggro and a worm's range)
PLAYERS = {"Claude"}  # the streamed player is never dismissed
STREAMER = "Claude"   # whose screen is on the stream: its camera follows the work
DEPOTS = ROOT / "config" / "depots.json"  # where builders fetch and idle workers hand in items
retiring = set()  # off-roster workers already told to hand in and leave
retire = {}       # name -> {since, tries, next}: how the walk home is going, while the worker is there
leaving = set()   # workers on their way home right now (the sentinel may call them back)
RETIRE_GRACE = 60  # seconds after which a worker that cannot get home no longer holds up the foreman
RESTART_DELAY = 30  # seconds before a rostered job that stopped is handed out again
THREATS_EVERY = 3  # seconds between two looks for enemies near the base
cache = {}


def returns():
    """Chests to hand items in to: those marked "returns" first, then the other depots."""
    depots = json.loads(DEPOTS.read_text())
    # Not the chests that hold one bus item each: leftovers would crowd the item out.
    return sorted((d for d in depots if d.get("returns") or "item" not in d), key=lambda d: not d.get("returns"))


def log(message):
    line = f"{time.strftime('%H:%M:%S')} {message}"
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_roster():
    return json.loads(ROSTER.read_text(encoding="utf-8"))


def near(threats, x, y):
    return any((t["x"] - x) ** 2 + (t["y"] - y) ** 2 < SAFE_DISTANCE ** 2 for t in threats)


issued = {}  # the job each worker was last given, to spot roster edits


def threat_boxes(now):
    """The ground to search for enemies: the 32-tile cells that hold our buildings and two
    cells around them, as a few boxes that do not overlap (from world.db, renewed every 2 min)."""
    if now < cache.get("boxes_until", 0):
        return cache.get("boxes")
    cache["boxes_until"] = now + 120
    try:
        from . import world
        db = world.connect()
        rows = db.execute("select x, y from entity where force = 'player' and type != 'character'").fetchall()
        db.close()
    except Exception:
        rows = []
    cache["boxes"] = cell_boxes({(math.floor(x / 32), math.floor(y / 32)) for x, y in rows})
    return cache["boxes"]


def cell_boxes(cells, margin=2, limit=60):
    """Boxes [x1, y1, x2, y2] in tiles covering the cells and `margin` cells around them:
    runs along x, with equal runs of neighbouring rows joined."""
    wide = {(cx + i, cy + j) for cx, cy in cells for i in range(-margin, margin + 1) for j in range(-margin, margin + 1)}
    runs = {}
    for cy in sorted({c[1] for c in wide}):
        xs = sorted(cx for cx, y in wide if y == cy)
        start = prev = xs[0]
        for cx in xs[1:] + [None]:
            if cx is None or cx != prev + 1:
                runs.setdefault(cy, []).append((start, prev))
                start = cx
            prev = cx
    boxes, open_ = [], {}
    for cy in sorted(runs):
        nxt = {}
        for run in runs[cy]:
            box = open_.get(run)
            if box and box[3] == cy * 32:
                box[3] = (cy + 1) * 32
            else:
                box = [run[0] * 32, cy * 32, (run[1] + 1) * 32, (cy + 1) * 32]
                boxes.append(box)
            nxt[run] = box
        open_ = nxt
    if len(boxes) > limit and not cache.get("boxes_warned"):
        cache["boxes_warned"] = True
        log(f"threats: the base needs {len(boxes)} search boxes, only the first {limit} are searched")
    return boxes[:limit] or None


def look_for_threats(now):
    if now < cache.get("threats_until", 0):
        return cache.get("threats", [])
    cache["threats_until"] = now + THREATS_EVERY
    boxes = threat_boxes(now)
    threats = json.loads((crew.call("threats", boxes) if boxes else crew.call("threats")) or "[]") or []
    if isinstance(threats, dict):  # an empty Lua table serialises as {}
        threats = []
    cache["threats"] = threats
    return threats


IDLE_GRACE = 10     # seconds a worker off the roster may stand idle before it is taken home

WALK_FAIL = re.compile(r"no path to (-?\d+),(-?\d+)")


def way_home(name, worker, r, now, ovens=None):
    """Commands that take a finished worker home, or None to wait (agent/handin.py). A worker
    with nothing in its hands just leaves. Otherwise plates go to their depot chests, ore into
    the furnaces that smelt it, coal into furnace fuel, the rest into return chests with room,
    nearest first, and then it leaves. A spot it found no path to is avoided on the next try;
    what has no place yet is kept, the worker waits off the standing spots and tries again,
    sooner while it is new. The reason is logged once per worker, never in a loop."""
    from . import handin
    if now < r["next"]:
        return None
    error = worker.get("error")
    items = worker.get("items") or {}
    if not items:
        if not r.get("bare"):
            r["bare"] = True
            log(f"{name} has nothing to do" + (f" (stopped: {error})" if error and not r.get("told") else "") + ": leaving")
        r["next"] = now + 5
        return [{"type": "leave"}]
    here = (worker["x"], worker["y"])
    bad = r.setdefault("bad", [])
    if error and error.startswith("walk:"):
        m = WALK_FAIL.search(error)
        if m:
            bad.append((int(m.group(1)), int(m.group(2))))   # that spot cannot be reached from here
        elif r.get("stand"):
            bad.append(r["stand"])
    r["fails"] = r.get("fails", 0) + 1 if error and r["tries"] else 0
    depots = handin.load()
    room = handin.room(depots, now)
    cmds, left = handin.route(here, items, depots, room, bad, handin.ovens(now) if ovens is None else ovens, now)
    r["tries"] += 1
    r["stand"] = next(((c["x"], c["y"]) for c in cmds if c["type"] == "walk"), None)
    from . import extent
    near_home = math.dist(here, handin.HOME) < extent.frac(handin.SITE_SHARE)   # the home area: where return blocks may go
    park = [{"type": "walk", "x": handin.PARK[0], "y": handin.PARK[1], "radius": 5}] \
        if near_home and math.dist(here, handin.PARK) > 8 else []
    if not cmds or len(bad) >= 8:
        why = ("nothing has room for " + ", ".join(f"{n} {i}" for i, n in sorted(left.items())[:4])) if cmds or not bad \
            else f"cannot reach a place to hand in ({error})"
        if r.get("told") != why:
            r["told"] = why
            log(f"{name} cannot hand in: {why}; waiting off the standing spots, trying again in 2 minutes")
        r["next"] = now + 120
        r["bad"] = []
        return park or None
    r["next"] = now + min(120, 5 * 2 ** r["fails"])
    if not r.get("said"):
        r["said"] = True
        where = ", ".join(sorted({c.get("item") or "chest" for c in cmds if c["type"] in ("store", "feed", "refuel")}))
        log(f"{name} has nothing to do" + (f" (stopped: {error})" if error else "") + f": handing in ({where}) and leaving")
    if left:   # only a part has a place now: bring that, then wait off the spots (leave would fail)
        return cmds + park
    return cmds + [{"type": "leave"}]


def step(roster, missing_since, known):
    status = crew.status()
    now = time.time()
    threats = look_for_threats(now)
    leaving.intersection_update(status)
    for name in [n for n in retire if n not in status]:
        del retire[name]

    for name in known - set(status):
        log(f"{name} is gone")
    known.clear()
    known.update(status)

    for name, spec in roster.items():
        if name == "_seen" or not isinstance(spec, dict) or "job" not in spec or len(spec.get("spawn") or ()) != 2:
            if not cache.get(("bad", name)):
                cache[("bad", name)] = True
                log(f"roster: {name} needs a spawn [x, y] and a job; ignored")
            continue
        worker = status.get(name)
        if worker is None:
            first = missing_since.setdefault(name, now)
            x, y = spec["spawn"]
            if now - first < RESPAWN_DELAY and name in missing_since.get("_seen", ()):
                continue
            if near(threats, x, y):
                continue
            crew.spawn(name, x, y)
            crew.order(name, spec["job"], loop=True)
            issued[name] = spec["job"]
            missing_since.pop(name, None)
            missing_since.setdefault("_seen", set()).add(name)
            log(f"{name} joined: {spec.get('role', 'worker')}")
        elif issued.get(name) != spec["job"]:
            if name in issued:
                log(f"{name}: job updated")
            # "next": the pass in hand is finished first (a hauler half way keeps its load's stops)
            crew.order(name, spec["job"], loop="next" if name in issued else True)
            issued[name] = spec["job"]
        elif worker.get("error") or (not worker.get("job") and not worker.get("doing") and not worker["queued"]):
            if now < cache.get(("restart", name), 0):
                continue  # a job that cannot run is not restarted every second
            cache[("restart", name)] = now + RESTART_DELAY
            if worker.get("error"):
                log(f"{name} stopped ({worker['error']}); restarting the job")
            crew.order(name, spec["job"], loop=True)

    # Anyone not on the roster with nothing left to do hands in their items and leaves.
    for name, worker in status.items():
        if name in roster or name in PLAYERS:
            continue
        # A standing job whose worker was taken off the roster ends here.
        retired = worker.get("job") and name not in retiring
        if not retired and (worker.get("doing") or worker["queued"]):
            if name not in leaving:
                retire.pop(name, None)  # called back to work (the sentinel does that)
            continue
        # A worker seen idle for the first time may be between its spawn and its first order
        # (2026-12-21: three tank drivers were sent off in that second and the assault called
        # them lost): it is taken home only when still idle IDLE_GRACE seconds later.
        r = retire.setdefault(name, {"since": now, "tries": 0, "next": 0})
        if not retired and name not in retiring and now - r["since"] < IDLE_GRACE:
            continue
        retiring.add(name)
        cmds = way_home(name, worker, r, now)
        if cmds:
            crew.order(name, cmds, True)
            leaving.add(name)

    if threats:
        log("enemies near: " + ", ".join(f"{t['count']} at {t['x']},{t['y']}" for t in threats))
    return status, threats


SKIP = 600      # seconds a plan sits out after failing the same way twice
STANDS = 300    # seconds a plan found complete is not asked about again (a loss ends that at once)


def failure(plan, error, state, now, round_=None):
    """Note a failed round or survey of a plan. The same failure twice in a row (within 15
    minutes) takes the plan out of the rotation for SKIP seconds. Returns True on the first."""
    sig = " ".join(str(error).split())[:300]
    fails = state.setdefault("fails", {})
    last = fails.get(plan)
    if last and last["sig"] == sig and round_ is not None and last["round"] == round_:
        return False  # several builders of one round with the same trouble count once
    again = last and last["sig"] == sig and now - last["time"] < 900
    if again:
        del fails[plan]
        state.setdefault("skip", {})[plan] = now + SKIP
        log(f"build {plan}: failed twice the same way ({sig}); skipped for {SKIP // 60} minutes")
    else:
        fails[plan] = {"sig": sig, "time": now, "round": round_}
    try:  # self-healing: littering inserters are taken away, a blocked plan is regenerated
        from . import autopilot
        autopilot.on_failure(plan, sig, bool(again), state, log)
    except Exception as error:
        log(f"error in heal: {error!r}"[:300])
    return not again


def pipeline():
    """Who builds: "walk" (teams of workers, agent/build.py) or "robots" (agent/robots.py lays
    ghosts where a roboport network covers the plan and walks the rest). One switch:
    "builder" in config/queue-pins.json."""
    try:
        stamp = PINS.stat().st_mtime_ns
        if cache.get("pipeline_at") != stamp:
            cache["pipeline_at"] = stamp
            cache["pipeline"] = json.loads(PINS.read_text(encoding="utf-8")).get("builder", "walk")
    except (OSError, ValueError, AttributeError):
        cache["pipeline"] = cache.get("pipeline", "walk")
    return cache.get("pipeline", "walk")


def team_prepare(path, workers, taken=None, floor=None, budget=None):
    """(plan, info, jobs, left) for one team, from the pipeline in charge. `taken`: what the
    teams sent a moment ago take from the depots {(chest, item): n}; this team plans without
    it. `floor`: {item: n} that stays in the depots."""
    from . import build
    if pipeline() == "robots":
        from . import robots
        return robots.prepare(path, workers=workers, partial=True, taken=taken, floor=floor, budget=budget)
    extra = {}
    if taken:
        extra["taken"] = taken
    if floor:
        extra["floor"] = floor
    if budget is not None:
        extra["budget"] = budget
    return build.prepare(path, workers=workers, partial=True, **extra)


def team_start(plan, jobs):
    from . import build
    if pipeline() == "robots" and isinstance(plan, dict) and ("_ghost" in plan or "_pending" in plan):
        from . import robots
        return robots.start(plan, jobs)
    return build.start(jobs)


FLOOR = {"iron-plate": 0.25, "copper-plate": 0.25, "repair-pack": 2.0}   # minutes of income that stay in the depots (repairs, ammunition)
EXEMPT = ("defense-", "returns-")   # plans that may pay from the floor
PASS = 3          # seconds between two looks at the queue
SURVEYS = 2.5     # seconds of plan surveys in one pass; the queue is taken up again where it stopped
UPS_MIN = 57.0    # below this no new team is sent (the server is the limit)
LEAST_SHARE = 1 / 30   # of the builder names: the server limit never goes below this
FOREMAN = RUNTIME / "foreman.json"   # what bin/status shows on its BUILD line
WORKING = {"place", "put", "take", "fell", "unbuild", "rotate", "pickup", "repair", "store"}


def health(state, now, tick=None):
    """Updates per second of the game over the last 10 s or more (game ticks over wall-clock
    time, one tiny RCON call), or None while there is no measurement yet."""
    mark = state.get("ups_mark")
    if mark and now - mark[0] < 10:
        return state.get("ups")
    if tick is None:
        from . import rcon
        tick = int(rcon.lua("rcon.print(game.tick)").strip())
    if mark and now > mark[0]:
        state["ups"] = round((tick - mark[1]) / (now - mark[0]), 1)
    state["ups_mark"] = (now, tick)
    return state.get("ups")


def crew_size(ups, last):
    """How many builders may be out: every builder name (crew_max()) while the server keeps up;
    when it falls below UPS_MIN the limit drops to four fifths, and comes back by a tenth a
    look. It never drops below LEAST_SHARE of the names."""
    if ups is None:
        return last
    if ups < UPS_MIN:
        return max(math.ceil(crew_max() * LEAST_SHARE), int(last * 0.8))
    return min(crew_max(), last + math.ceil(crew_max() / 10))


def crew_max():
    """Builders out at once at most: as many as there are builder names (build.NAMES)."""
    from . import build
    return len(build.NAMES)


WHY_EVERY = 60       # seconds between two 'nothing sent' explanations
ALLOCATE_EVERY = 15   # seconds a schedule.allocation (about 0.4 s, no RCON) is used for


def allocation(state, now, room):
    """schedule.allocation for `room` free builders: {"builders": {plan: n}, "plans": {plan:
    {item: n}}, "urgent", "weights", "short"}; renewed every ALLOCATE_EVERY seconds and
    when the free builders changed by half. None when it fails (nothing is sent then)."""
    got = state.get("alloc")
    if got and now - got[0] < ALLOCATE_EVERY and abs(got[1] - room) <= room / 2:
        return got[2]
    try:
        from . import schedule
        # plans seen standing (nothing to place, file unchanged) get no builders of this round
        sts = state.get("stands", {})
        mtime = {n: (ROOT / "plans" / f"{n}.json").stat().st_mtime for n in sts if (ROOT / "plans" / f"{n}.json").exists()}
        skip = {n for n, seen in sts.items() if mtime.get(n) == seen[0] and now - seen[1] < STANDS}
        alloc = schedule.allocation(builders=room, skip=skip)
    except (Exception, SystemExit) as error:
        if not cache.get("alloc_warned"):
            cache["alloc_warned"] = True
            log(f"build: schedule.allocation failed ({error!r}); nothing is sent until it works"[:300])
        alloc = None
    state["alloc"] = (now, room, alloc)
    return alloc


def depot_floor():
    """{item: n} that stays in the depots: FLOOR minutes of what the factory makes of it."""
    from . import extent
    made = extent.income()
    return {item: math.ceil(minutes * (made.get(item) or 0)) for item, minutes in FLOOR.items() if made.get(item)}


def guards_max():
    """Automatic guard pairs at most: one per GUARD_SPACING tiles of the factory's outline."""
    from . import extent
    return max(1, math.ceil(2 * math.pi * extent.extent()["radius"] / GUARD_SPACING))


def account(state, status, out, now, limit, sent=0):
    """What bin/status shows: builders working / walking / waiting, where their time went
    (ticks per kind of command since the director started) and the binding limit."""
    working = walking = waiting = 0
    spent = state.setdefault("spent", {})
    for name, o in out.items():
        w = status.get(name)
        if not w:
            continue
        last = o.setdefault("spent", {})
        for kind, ticks in (w.get("spent") or {}).items():
            spent[kind] = spent.get(kind, 0) + ticks - last.get(kind, 0)
            last[kind] = ticks
        if o["failed"]:
            continue
        doing = w.get("doing")
        if doing == "walk":
            walking += 1
        elif doing in WORKING:
            working += 1
        else:
            waiting += 1
    state["build_limit"] = limit
    if now < state.get("account_next", 0) and not sent:
        return
    state["account_next"] = now + 5
    data = {"time": now, "working": working, "walking": walking, "waiting": waiting,
            "homebound": sum(1 for n, o in out.items() if o["failed"] and n in status),
            "plans": len({o["plan"] for n, o in out.items() if not o["failed"] and n in status}),
            "limit": limit, "ups": state.get("ups"), "crew": state.get("crew_cap", crew_max()),
            "spent": spent, "since": state.setdefault("spent_since", now)}
    try:
        write_atomic(FOREMAN, json.dumps(data, ensure_ascii=False) + "\n")
    except OSError:
        pass


def foreman(status, state):
    """Build every plan the scheduler gives builders (schedule.allocation: urgent first, then
    by weight), as many at a time as the depots can pay for (crew_size in all). Several teams
    are sent in one pass;
    a pass spends at most SURVEYS seconds asking the game and the next one goes on where it
    stopped. A team's takes stay reserved for HOLD seconds, so a plan further down never takes
    what a plan before it was promised; FLOOR minutes of income stay in the depots for repairs and defence.
    A plan the depots cannot pay a worthwhile round for is looked at again once every other
    plan in the order has been surveyed (state["surveys"] counts them)
    seconds and holds nobody up. A plan that fails twice the same way sits out for ten
    minutes. No new team is sent while the game runs below UPS_MIN."""
    from collections import Counter
    from . import build
    now = time.time()
    out = state.setdefault("out", {})  # builder -> {plan, round, failed: its work has ended}
    for name in list(out):
        worker = status.get(name)
        if worker is None:
            del out[name]
        elif not out[name]["failed"] and (worker.get("error") or not (worker.get("doing") or worker["queued"])):
            out[name]["failed"] = True  # its work is over: what happens on the way home does not count
            if worker.get("error"):
                failure(out[name]["plan"], worker["error"], state, now, out[name]["round"])
    if now < state.get("next", 0):
        return account(state, status, out, now, state.get("build_limit"))
    state["next"] = now + PASS
    from . import casualty   # plans whose workers keep dying get no walkers (docs/defense-v3.md)
    from . import robots
    try:
        casualty.tick(now, log)
    except Exception as error:
        log(f"error in casualty: {error!r}"[:300])
    names = set(build.NAMES)
    here = sum(1 for n in status if n in names)            # every builder in the game, also on its way home
    busy = [n for n in out if n in status and not out[n]["failed"]]
    try:
        ups = health(state, now)
    except (OSError, ValueError):
        ups = None
    cap = state.get("crew_cap", crew_max())
    if state.get("ups_mark") and state["ups_mark"][0] != state.get("ups_used"):
        state["ups_used"] = state["ups_mark"][0]   # one step per measurement
        cap = state["crew_cap"] = crew_size(ups, cap)
    try:   # agent/perf.py measures the script cost: below its UPS share the builders shrink
        from . import perf
        if not perf.ups_ok():
            # never below the floor crew_size keeps: allow() scales what is out, and with nobody
            # out it gave 0 for good ("builders 0 of 0 out" for half an hour, 2026-12-20)
            cap = min(cap, max(math.ceil(crew_max() * LEAST_SHARE), perf.allow("builder", len(busy))))
    except (Exception, SystemExit):
        pass
    active = {out[n]["plan"] for n in busy}
    room = min(len(build.NAMES) - here, cap - len(busy))
    if ups is not None and ups < UPS_MIN:
        return account(state, status, out, now, f"server health ({ups:g} UPS)")
    if room <= 0:
        return account(state, status, out, now, f"builders ({len(busy)} of {cap} out)")
    held = state.setdefault("held", [])   # [(until, takes)] of the teams sent a moment ago
    held[:] = [h for h in held if h[0] > now]
    taken = Counter()
    for _, takes in held:
        taken.update(takes)
    stands, skip, starved = state.setdefault("stands", {}), state.setdefault("skip", {}), state.setdefault("starved", {})
    started, sent, short, deadline = 0, 0, 0, time.time() + SURVEYS
    alloc = allocation(state, now, room)
    budgets = {}
    state.setdefault("surveys", 0)
    if not alloc:
        return account(state, status, out, now, "scheduler (schedule.allocation failed)")
    # Every plan the scheduler gave materials is built at once (urgent first when builders
    # are scarce), each with its builders.
    weights = alloc.get("weights") or {}
    planned = alloc.get("builders") or {}
    order = [n for n in alloc.get("urgent") or [] if n in planned]
    order += sorted((n for n in planned if n not in order), key=lambda n: -weights.get(n, 0))
    order = [n for n in order if n not in active and skip.get(n, 0) <= now]
    # The survey time runs out within one big plan or two: the next pass goes on from the plan
    # where it stopped, so a plan at the head that is surveyed and not sent (robots-fab, one
    # entity short, 2026-12-20) cannot hold every plan behind it unseen.
    resume = state.pop("survey_resume", None)
    if resume in order:
        k = order.index(resume)
        order = order[k:] + order[:k]
    # The scheduler's per-plan material shares are not used as caps: split over 50 plans
    # they left every plan short of a worthwhile round and nothing was built (23:03-23:15,
    # 1,600 iron and 8,000 copper in the depots). Plans draw in weight order instead, each
    # planned on what the plans before it took (`taken`).
    shares = dict(planned)
    short += len(alloc.get("short") or {})
    why = {}   # plan -> why this pass did not send it (logged every WHY_EVERY seconds)
    nests = None   # the map's spawners and worms, read once a pass when a walking team is at hand
    for name in order:
        if room <= 0:
            break
        if starved.get(name, 0) > state["surveys"]:
            short += 1
            why[name] = f"starved for {starved[name] - state['surveys']} more surveys"
            continue
        path = ROOT / "plans" / f"{name}.json"
        bar = casualty.barred(name, now)
        if bar and pipeline() != "robots":
            why[name] = bar
            continue
        try:
            stamp = path.stat().st_mtime
            seen = stands.get(name)
            if seen and seen[0] == stamp and now - seen[1] < STANDS:
                why[name] = "stands"
                continue
            if time.time() > deadline:
                why[name] = "survey time over"
                state["survey_resume"] = name
                break   # the next pass goes on: what was looked at is remembered (stands, starved, active)
            floor = None if name.startswith(EXEMPT) else depot_floor()
            state["surveys"] += 1
            plan, info, jobs, left = team_prepare(path, min(shares.get(name, room), room), taken, floor, budgets.get(name))
        except (SystemExit, OSError, ValueError, KeyError, RuntimeError) as problem:
            if failure(name, problem, state, now):
                log(f"build {name}: {' '.join(str(problem).split())[:300]}")
            continue  # the plans behind it are not held up
        if not name.startswith(casualty.EXEMPT) and not casualty.power_exempt(name) and any(cmds for _, _, cmds in jobs):
            if nests is None:
                nests = robots.enemy_grid()
            jobs, cut, spot = casualty.out_of_reach(plan, jobs, nests)
            if cut:
                left += cut
                if name not in state.setdefault("reach_told", set()):
                    state["reach_told"].add(name)
                    log(f"build {name}: {cut} pieces within a worm's reach of a nest (e.g. {spot[0]},{spot[1]}): no walking builders "
                        f"there (bin/assault order {spot[0]},{spot[1]}, or robots)")
                if not jobs:
                    starved[name] = state["surveys"] + len(order)
                    why[name] = f"{cut} pieces within a worm's reach of a nest at {spot[0]},{spot[1]}"
                    continue
        if bar and any(cmds for _, _, cmds in jobs):
            jobs, left = casualty.no_walkers(jobs), left + sum(len(part) for part, _, cmds in jobs if cmds)
            if not jobs:   # nothing for robots: looked at again after every other plan
                starved[name] = state["surveys"] + len(order)
                why[name] = bar
                continue
        placing = sum(len(part) for part, _, _ in jobs)
        if not placing and not left and isinstance(plan, dict) and plan.get("_pending"):
            continue  # robots are building it
        if not placing and not left:
            if name in state.setdefault("unfinished", set()):
                state["unfinished"].discard(name)
                state["sched_next"] = 0   # a plan is finished: the scheduler looks at the order again
                state.setdefault("sched_why", f"{name} stands")
            stands[name] = (stamp, now)
            starved.pop(name, None)
            continue  # this plan stands; look at the next one
        # An urgent plan (pinned first, power, defence) places whatever the depots can pay for:
        # waiting for a worthwhile round there held the robot fab and the power plants for long.
        worthwhile = 1 if name in ((alloc or {}).get("urgent") or ()) else min(10, placing + left)
        if placing < worthwhile:
            # The depots cannot pay for a worthwhile round: look again in a while, go on with the rest.
            if name not in state.setdefault("starved_told", set()):
                state["starved_told"].add(name)
                log(f"build {name}: waiting for materials ({placing} of {placing + left} affordable); the plans behind it go on")
            starved[name] = state["surveys"] + len(order)   # after one look at every other plan
            short += 1
            why[name] = f"affords {placing} of {placing + left}"
            continue
        state.setdefault("starved_told", set()).discard(name)
        state.setdefault("unfinished", set()).add(name)
        try:
            team = team_start(plan, jobs)
        except SystemExit as problem:
            log(f"build {name}: {' '.join(str(problem).split())[:300]}")
            break
        state["round"] = state.get("round", 0) + 1
        for n in team:
            out[n] = {"plan": name, "round": state["round"], "failed": False}
        takes = Counter()
        for _, kit, _ in jobs:
            takes.update(getattr(kit, "takes", None) or {})
        if takes:
            held.append((now + HOLD, takes))
            taken.update(takes)
        active.add(name)
        room -= len(team)
        started += 1
        sent += len(team)
        state.setdefault("lefts", {})[name] = left
        log(f"build {name}: {len(jobs)} builders placing {placing}, {left} left for later"
            + (f" ({len(active)} plans at once)" if len(active) > 1 else ""))
    try:   # a power-critical repair not being built is logged and raised, never starved silently
        from . import powercrit
        powercrit.watch(why, active, log, now)
    except Exception as error:
        log(f"error in powercrit: {error!r}"[:300])
    short += sum(1 for n in active if state.get("lefts", {}).get(n))
    skipped = [n for n in planned if skip.get(n, 0) > now]
    if now >= state.get("why_next", 0) and not started:
        state["why_next"] = now + WHY_EVERY
        told = ", ".join(f"{n}: {w}" for n, w in list(why.items())[:12])
        log(f"build: nothing sent (room {room}, active {len(active)}, order {len(order)},"
            f" sitting out {len(skipped)}): {told}"[:600])
    if room <= 0:
        limit = f"builders ({cap} out)"
    elif short:
        limit = f"depot stock ({short} plans wait for materials)"
    elif started or active:
        limit = None
    else:
        limit = "no buildable plan"
    account(state, status, out, now, limit, sent)


def returns_room(status, state):
    """Every 30 s: enough room for what finished workers carry? If not, blocks of return
    chests are planned and queued first (agent/handin.py), sized from what waits."""
    from collections import Counter
    from . import handin
    now = time.time()
    if now < state.get("returns_next", 0):
        return
    state["returns_next"] = now + 30
    if not state.get("returns_adopted"):
        state["returns_adopted"] = True
        handin.adopt(log, forced)   # blocks counted on whose plan went missing are planned again
    carried = Counter()
    for name in retire:
        carried.update((status.get(name) or {}).get("items") or {})
    depots = handin.load()
    need = handin.want(carried, depots, handin.room(depots, now, fresh=True))
    if need > 0:
        handin.more_room(log, forced, need)


def guards_pass(status, state):
    """Run-time guards (agent/guards.py): repeated errors, idle builders, dry research, stuck gates."""
    from . import guards
    guards.runtime(state, status)


def camera(status, state, threats=()):
    """The stream camera: agent/cameraman.py scores what is worth showing (fights, losses,
    builders, finished plans) and moves the streamed player's remote view. `bin/look` holds win."""
    from . import cameraman
    cameraman.shoot(status, state, threats)


def database(state):
    """Keep runtime/world.db fresh: one strip of the live tables and the world journal every
    LIVE_EVERY s, the map scan every MAP_EVERY s (2 minutes without a journal), recipes and
    technologies whenever the research changes."""
    from . import world
    now = time.time()
    if now < state.get("db", 0):
        return
    state["db"] = now + LIVE_EVERY   # one strip of the base box per sync: a round in about 20 s
    db = world.connect()
    world.sync_live(db)
    current = db.execute("select value from meta where key = 'research'").fetchone()
    if current and current[0] != state.get("db_research"):
        if "db_research" in state:
            state["sched_next"] = 0   # research moved on: the scheduler looks at the order again
            state.setdefault("sched_why", f"research is now {current[0]}")
        state["db_research"] = current[0]
        world.sync_static(db)
    # The journal (lua/modules/world.lua) tells what was built, removed and turned as it happens.
    # While it runs, the block-by-block scan of the base is only the check behind it (ore
    # amounts, trees, anything an event missed), every MAP_EVERY s; without it, every 2 minutes
    # as before. A journal that overflowed in the game is made good by a scan at once.
    journal = world.drain_journal(db)
    if "db_map" not in state and journal:
        # A restarted director does not scan the base again at once (94 s, a tenth of the ticks):
        # the next scan is due MAP_EVERY after the last one world.db remembers.
        try:
            state["db_map"] = int(world.meta(db, "base_scanned_at") or 0) + MAP_EVERY
        except ValueError:
            pass
    if journal and (journal["stood"] or journal["went"]):
        world.update_base_box(db)
        db.commit()
    if journal and journal["lost"]:
        log("world journal lost lines: scanning the base")
        state["db_map"] = 0
    if journal is None and not state.get("journal_missing"):
        log("world journal not available (bin/crew load world): the base is scanned every 2 minutes")
    state["journal_missing"] = journal is None
    if now >= state.get("db_map", 0):
        state["db_map"] = now + (MAP_EVERY if journal else 120)
        world.scan()
    if now >= state.get("db_outposts", 0):
        # With the journal a loss at an outpost is told when it happens; the scans (15 s of
        # calls a pass, 2026-12-20) are then the check behind it, like the base scan.
        state["db_outposts"] = now + (OUTPOSTS_EVERY if journal else 15)
        outposts(db, state, now)
    db.close()


def plan_boxes():
    """{plan: (x1, y1, x2, y2)} of every plan file, cached by modification time."""
    boxes = cache.setdefault("plan_boxes", {})
    for path in (ROOT / "plans").glob("*.json"):
        stamp = path.stat().st_mtime
        got = boxes.get(path.stem)
        if got and got[0] == stamp:
            continue
        try:
            ents = json.loads(path.read_text(encoding="utf-8")).get("entities") or []
            xs, ys = [e["x"] for e in ents], [e["y"] for e in ents]
            boxes[path.stem] = (stamp, (min(xs) - 2, min(ys) - 2, max(xs) + 2, max(ys) + 2) if ents else None)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            boxes[path.stem] = (stamp, None)
    return {n: b for n, (_, b) in boxes.items() if b}


def outposts(db, state, now):
    """Plans outside the base box are not in the 2-minute map scan, so a loss there went unseen
    for up to half an hour and nothing was repaired. Every database pass scans a share of them:
    first those with enemies seen near them, then the rest in turn, so every plan is looked at
    within OUTPOST_ROUNDS passes whatever the number of plans."""
    from . import world
    base = world.base_box(db)
    boxes = plan_boxes()
    def inside(b):
        return base and b[0] >= base[0] and b[1] >= base[1] and b[2] <= base[2] and b[3] <= base[3]
    out = sorted(n for n, b in boxes.items() if not inside(b))
    if not out:
        return
    threats = cache.get("threats") or []
    def hit(b):
        return any(b[0] - 64 <= t["x"] <= b[2] + 64 and b[1] - 64 <= t["y"] <= b[3] + 64 for t in threats)
    first = [n for n in out if hit(boxes[n])]
    per = max(1, math.ceil(len(out) / OUTPOST_ROUNDS))
    i = state.get("outpost_i", 0) % len(out)
    turn = (out + out)[i:i + per]
    state["outpost_i"] = i + per
    for n in dict.fromkeys(first + turn):
        world.scan(area=tuple(math.floor(v) for v in boxes[n]))


def research(state):
    """Keep the research queue full, following the plan in techplan.py."""
    from . import techplan
    now = time.time()
    if now < state.get("research", 0):
        return
    state["research"] = now + 60
    added, state["research_queue"] = techplan.fill_queue(techplan.fetch_tree())
    if added:
        log("research queued: " + ", ".join(added))


def robot_frontier(state):
    """Every 5 minutes, once construction robots are researched and the robots pipeline is on:
    when no roboport ring is waiting to be built, lay the next one (agent/robots.py frontier)."""
    now = time.time()
    if now < state.get("ring_next", 0):
        return
    state["ring_next"] = now + 300
    from . import robots
    if not robots.techs().get("construction-robotics", {}).get("done"):
        return
    pending = [q for q in (ROOT / "plans").glob("robots-ring-*.json") if q.stem not in state.get("stands", {})]
    if pending:
        return
    # The roboport cover is always wider than the pollution cloud (user, 2026-12-20; docs/robots.md 4.6).
    rep = robots.cloud_cover(save=True, quiet=True)
    if rep.get("plan"):
        log(f"robots: cloud cover {rep['plan']}: {len(rep['added'])} roboports, {len(rep['uncovered_planned'])} chunks outside")
        return
    if pipeline() == "robots":
        robots.frontier(save=True, quiet=True)
        log("robots: the next roboport ring is laid out")


def power(state):
    """Every 30 s: look at the power plant (power.py) and hand the next power stage to the
    scheduler before a brown-out (autopilot.force; urgent when the plant is at its limit)."""
    from . import power as watchdog
    now = time.time()
    if now < state.get("power", 0):
        return
    state["power"] = now + 30
    try:  # power2 knows the whole roadmap (solar, nuclear); power.watch is the fallback
        from . import power2
        w = power2.watch()
    except (Exception, SystemExit) as error:
        if not cache.get("power2_warned"):
            cache["power2_warned"] = True
            log(f"power: power2.watch failed ({error!r}); using power.watch"[:300])
        w = watchdog.watch()
    state["power_watch"] = w
    news = (w["queue"], tuple(w["advice"]), tuple(w.get("research") or ()), w.get("scout_uranium"))
    if news != state.get("power_news"):
        state["power_news"] = news
        log(w["line"])
    if w["queue"] and (w["queue"], bool(w["urgent"])) != state.get("power_forced"):
        state["power_forced"] = (w["queue"], bool(w["urgent"]))
        forced(w["queue"], w["why"], urgent=bool(w["urgent"]))
        log(f"power: wanted {w['queue']}" + (" first" if w["urgent"] else "") + f" ({w['why']})")


def power_ties(state):
    """Every 10 minutes, in its own thread (the scan is the doctor's bounded strips, ~15 s): every
    pole island with machines on it gets a tie plan to the main network (power2.ties_tick; the
    rule leaves remote small loads on solar) and the scheduler is asked for each tie that does
    not stand yet, urgent: an island is machines standing idle."""
    from . import power2
    out = power2.ties_tick(state)
    if not out:
        return
    for name in out["pending"]:
        forced(name, "pole island with machines on it: tie to the main network (bin/power2 tick)", urgent=True)
    news = (tuple(out["pending"]), tuple(out["skipped"]))
    if news != state.get("ties_news"):
        state["ties_news"] = news
        log(f"power ties: {out['islands']} islands with machines; building {', '.join(out['pending']) or 'none'}"
            + (f"; {'; '.join(out['skipped'])}" if out["skipped"] else ""))


def defence(state):
    """Every minute: bin/threat's observation (agent/threat.py). It writes
    runtime/threat-nests.json and runtime/threat.json, which the perimeter ring, the atlas, the
    defence generators and bin/status read. What to build against the threat is the ring's
    and the scheduler's defence gate; survival research is agent/techplan.py's."""
    from . import threat
    now = time.time()
    if now < state.get("defence", 0):
        return
    state["defence"] = now + 60
    a = threat.analyse(threat.observe())
    state["defence_last"] = [a["verdict"]]


TRAIN_FUEL_EVERY = 300


def train_fuel(state):
    """Every 5 minutes: coal for the locomotives that stand dry (agent/rail.py refuel)."""
    from . import rail
    now = time.time()
    if now < state.get("train_fuel_next", 0):
        return
    state["train_fuel_next"] = now + TRAIN_FUEL_EVERY
    names = rail.refuel(log=log)
    if names:
        log(f"rail fuel: {', '.join(names)} sent")


WOOD_LOW = 40      # wood in the depots below which a helper cuts trees (a small pole: 1 wood -> 2 poles)
WOOD_TREES = 30    # trees per trip (4 wood each)
WOOD_EVERY = 300   # seconds between two looks


def wood(state):
    """Every 5 minutes: wood in the depots (world.db stock of the depot chests). Below WOOD_LOW a
    helper cuts the WOOD_TREES nearest trees (build.lumber); what it carries is handed in when it
    finishes, like every helper's load. Small poles, mall-1/-2 and the NW plant stood for hours
    on 'wood 2/10' (2026-12-20) because nothing cut trees by itself."""
    from . import build, schedule
    now = time.time()
    if now < state.get("wood_next", 0):
        return
    state["wood_next"] = now + WOOD_EVERY
    if any(n in crew.status() for n in state.get("wood_crew", ())):
        return
    have = schedule.World().depot["wood"]
    if have >= WOOD_LOW:
        return
    try:
        state["wood_crew"] = build.lumber(WOOD_TREES) or []
        log(f"wood: depots hold {have} (< {WOOD_LOW}): {', '.join(state['wood_crew'])} cuts {WOOD_TREES} trees")
    except SystemExit as why:
        log(f"wood: depots hold {have}; {why}")


SALVAGE_EVERY = 180   # seconds between two salvage dispatches


def salvage(state):
    """Every 3 minutes: helpers loot the corpses of fallen workers away from the nests
    (build.salvage); their loot goes to the depots when they finish. Leaves helpers for
    scraps and lumber (at most half of the free ones)."""
    from . import build
    now = time.time()
    if now < state.get("salvage_next", 0):
        return
    state["salvage_next"] = now + SALVAGE_EVERY
    free = build.helpers_free()
    if free < 2 or not build.salvage_targets():
        return
    import contextlib, io
    with contextlib.redirect_stdout(io.StringIO()) as out:
        try:
            names = build.salvage(min(3, free // 2))
        except SystemExit as why:
            names = []
            print(why)
    if names:
        log(f"{out.getvalue().strip()}: {', '.join(names)}")


WATCH_EVERY = 1800  # seconds between two early-nest watches (each plans assaults: 50-90 s of RCON reads, game stalls; 2026-12-20)
# Off after the east strike of 2026-12-20 12:36 (all four workers died within 16 s of the first
# worm strike, before a turret stood): the watch only reports until the worker-damage model of
# agent/assault.py matches what happened.
EARLY_STRIKE = False


def early_nests(state):
    """Every 5 minutes while no assault runs: bin/assault watch (docs/assault.md). New nests are
    killed while they have 1-3 spawners (wiki 敵: a settling group never becomes a nest when it is
    found early); the nearest one with an ok plan is struck."""
    import subprocess
    now = time.time()
    if now < state.get("watch_next", 0):
        return
    state["watch_next"] = now + WATCH_EVERY
    from . import autopilot, schedule
    if autopilot.assault_pids():
        return
    go, _, why = schedule.allowance("assault")
    out = subprocess.run([str(ROOT / "bin" / "assault"), "watch", "--json"], cwd=ROOT,
                         capture_output=True, text=True, timeout=240)
    try:
        res = json.loads(out.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        log(f"watch: no answer ({out.stderr.strip()[-200:]})")
        return
    new = [e for e in res.get("early", []) if e.get("new")]
    if new:
        log("watch: new early nests " + " ".join(f"({e['x']:.0f},{e['y']:.0f}) {e['spawners']}sp" for e in new))
    if res.get("ready") and go and EARLY_STRIKE and not autopilot.assault_pids():
        x, y = res["ready"]
        subprocess.Popen([str(ROOT / "bin" / "assault"), "run", f"{x},{y}", "--mode", "creep",
                          "--workers", str(res["workers"])], cwd=ROOT, stdin=subprocess.DEVNULL,
                         stdout=open(ROOT / "runtime" / "logs" / "assault-strike.out", "a"),
                         stderr=subprocess.STDOUT, start_new_session=True)
        log(f"watch: strike on the early nest ({x:.0f},{y:.0f}) with {res['workers']} workers")
    elif res.get("ready"):
        log(f"watch: early nest {res['ready']} has an ok plan; not struck "
            f"({'the assault budget says no: ' + why if not go else 'EARLY_STRIKE is off'})")


def ammo(state):
    """Every minute: the quartermaster samples the turrets, warns about those running low, and
    rewrites the ammo haulers' loops in the roster when the turrets changed (quartermaster.py)."""
    now = time.time()
    if now < state.get("ammo", 0):
        return
    state["ammo"] = now + 60
    try:
        from . import quartermaster
        out = quartermaster.tick(state)
        warned = state.setdefault("ammo_warned", {})
        for w in out.get("warn") or []:
            if now - warned.get(w["at"], 0) >= 600:
                warned[w["at"]] = now
                log("ammo: " + w["text"])
        entries = out.get("roster")
        if entries is not None:
            roster = load_roster()
            new = {n: spec for n, spec in roster.items() if n not in quartermaster.HAULERS or n in entries}
            new.update(entries)
            if new != roster:
                from .paths import write_atomic
                write_atomic(ROSTER, json.dumps(new, ensure_ascii=False, indent=1) + "\n")   # read by the foreman's thread
                log("ammo: hauler loops updated")
    except (Exception, SystemExit) as error:  # never stops the loop
        log(f"error in ammo: {error!r}")


GUARD_SPACING = 128   # tiles of the factory's outline (a circle of extent radius) per automatic guard pair at most


# Defence v3 (docs/defense-v3.md, user 2026-12-20): no more turrets dropped wherever enemies show up,
# and no perimeter ring that rewrites other plans: concentrated bastions instead. Both kept as code,
# switched off.
SCATTER_GUARDS = False
PERIMETER_RING = False


def guard_spot(x, y, why, state, least=4):
    """Two loaded gun turrets at x,y unless turrets cover it already: a plan the scheduler
    takes as urgent (autopilot.force). Returns the plan's path, or None. `least`: how many of our buildings must stand within 20 tiles."""
    if not SCATTER_GUARDS:
        return None
    from . import rcon
    from .layout import Plan
    spots = state.get("guarded")
    if spots is None:
        # Guards ordered before a restart keep their ground.
        spots = state["guarded"] = []
        for path in (ROOT / "plans").glob("defense-auto-*.json"):
            es = json.loads(path.read_text(encoding="utf-8"))["entities"]
            if es:
                spots.append((round(sum(e["x"] for e in es) / len(es)), round(sum(e["y"] for e in es) / len(es))))
    x, y = round(x), round(y)
    if any(abs(x - gx) + abs(y - gy) < 16 for gx, gy in spots):
        return None
    from . import safepath
    if safepath.near((x, y), safepath.load()):
        return None  # inside a nest's circle the builder dies on the way: the ring and bin/assault hold it
    covered = rcon.lua('rcon.print(game.surfaces[1].count_entities_filtered{name="gun-turret", '
                       f'force="player", position={{{x}, {y}}}, radius=12}})').strip()
    spots.append((x, y))
    ours = rcon.lua('rcon.print(game.surfaces[1].count_entities_filtered{force="player", '
                    f'position={{{x}, {y}}}, radius=20, type={{"transport-belt", "mining-drill", "furnace", "assembling-machine", '
                    '"electric-pole", "boiler", "generator", "lab", "pipe", "inserter", "container"}}}})').strip()
    if covered not in ("0", "1") or not ours.isdigit() or int(ours) < least:
        return None  # covered already, or only workers out in the wild (an assault)
    number = max([int(p.stem.rsplit("-", 1)[1]) for p in (ROOT / "plans").glob("defense-auto-*.json")
                  if p.stem.rsplit("-", 1)[1].isdigit()] + [0]) + 1
    if number > guards_max():
        return None
    try:  # unbuilt posts of the perimeter ring near the spot go first (they are where turrets belong)
        from . import perimeter
        posts = perimeter.claim_posts(x, y, 2)
    except (Exception, SystemExit):
        posts = []
    plan = Plan(f"defense-auto-{number:02d}", f"Automatic guard at ({x},{y}): {why}.")
    placed = 0
    for tx, ty in posts:
        if placed < 2 and plan.add("gun-turret", tx, ty, optional=True, put={"firearm-magazine": 20}):
            placed += 1
    for r in range(2, 9):
        for dx, dy in ((r, 0), (-r, 0), (0, r), (0, -r), (r, r), (-r, -r), (r, -r), (-r, r)):
            if placed < 2 and plan.add("gun-turret", x + dx, y + dy, optional=True, put={"firearm-magazine": 20}):
                placed += 1
    if not placed:
        return None
    path = plan.save()
    forced(plan.name, why)
    log(f"guard: {placed} turrets ordered at {x},{y} ({why}, no turret in reach)")
    return path


def guard(threats, state):
    """Nobody watches the base: every enemy group that reaches our buildings where no turret
    covers it gets two loaded gun turrets on the spot, as an urgent plan. The scheduler
    rebuilds what was lost: every standing plan stays wanted. (The sentinel orders
    the same where something was destroyed or damaged, and has it built at once.)"""
    now = time.time()
    if not threats or now < state.get("guard", 0):
        return
    state["guard"] = now + 20
    for t in sorted(threats, key=lambda t: -t["count"]):
        if guard_spot(t["x"], t["y"], f"{t['count']} enemies", state):
            return


def forced(name, why="", drop=False, urgent=True):
    """Tell the scheduler (agent/autopilot.py) that a plan is wanted (urgent: before the
    rest), or taken out, on purpose: its next pass keeps it so."""
    try:
        from . import autopilot
        autopilot.drop(name) if drop else autopilot.force(name, why, urgent=urgent)
    except Exception as error:
        log(f"error in forced: {error!r}"[:300])


def perimeter(state):
    """Every 5 minutes: the turret ring around the factory outline (agent/perimeter.py). Ring
    sectors that face a hot nest are wanted at once (the scheduler's defend tier weighs them).
    Outgrown turrets (inside the ring, others
    in range) are picked up by helpers and leave their plans."""
    from . import attention, perimeter as ring
    now = time.time()
    if now < state.get("perimeter", 0):
        return
    state["perimeter"] = now + 300
    out = ring.tick(state, act=True)   # turrets the ring has made useless are picked up at once: they cost factory density
    for note in out.get("notes") or []:
        log("perimeter: " + note)
    hot = out.get("hot") or []
    new = [p for p in hot if p not in state.setdefault("perimeter_hot", [])]
    state["perimeter_hot"] = list(hot)
    for p in new:
        forced(p, "faces a hot nest")
    if new:
        log("perimeter: wanted first (hot nest): " + ", ".join(new))
    picks = out.get("pickup") or []
    if picks:
        attention.note("director", "perimeter-pickup", f"{len(picks)} turrets inside the ring are no longer needed: "
                       + ", ".join(f"({x:g},{y:g})" for x, y in picks[:6]), "bin/perimeter pickup --dry   # then: bin/perimeter pickup",
                       level="info")
    else:
        attention.clear("director", "perimeter-pickup")
    state["perimeter_out"] = {"queue": out.get("queue"), "hot": hot, "pickup": len(picks), "line": state.get("perimeter_line")}


def watch(status, state):
    """The sentinel's pass (sentinel.py): losses reported by the game are answered at once."""
    from .sentinel import Sentinel
    guard_ = state.get("sentinel")
    if guard_ is None:
        guard_ = state["sentinel"] = Sentinel(log=log, guard=lambda x, y, why: guard_spot(x, y, why, state, least=1))
    touched = guard_.tick(status, leaving, state.get("power_watch"))
    for plan in touched:
        state.setdefault("stands", {}).pop(plan, None)  # the foreman looks at it again
    if touched:
        state["next"] = 0
    if guard_.power_check:
        guard_.power_check = False
        state["power"] = 0  # a power building was lost: look at the plant in this pass
    # A fuel run changes the boilers: the next look is fresh, not half a minute old.
    if "coal" in guard_.tasked.values():
        state["power"] = min(state.get("power", 0), time.time() + 10)


def autopilot_pass(status, state):
    """Scheduler, self-healing, the assault campaign, milestones, state for bin/status
    (agent/autopilot.py); also the heartbeat bin/watchdog looks at."""
    from . import autopilot
    autopilot.tick(status, state, log, leaving)


def endgame(state):
    """Every minute: the rocket block's own one-off steps (agent/rocket.py tick: satellites,
    launches it holds or releases, see docs/rocket.md)."""
    now = time.time()
    if now < state.get("endgame_next", 0):
        return
    state["endgame_next"] = now + 60
    from . import rocket
    for line in rocket.tick(state) or []:
        log("rocket: " + line)
    # Rebuilt machines lose their wires and conditions: put the oil gates back (agent/oil2.py fit).
    if now >= state.get("oilfit_next", 0):
        state["oilfit_next"] = now + 600
        from . import oil2
        line = oil2.fit()
        if not line.startswith("fit: nothing"):
            log("oil2: " + line)
    # Plans bitten again and again get a bastion on the side the attacks come from (bin/defense3 guard).
    if now >= state.get("guard_next", 0):
        from . import defense3
        state["guard_next"] = now + defense3.GUARD_EVERY
        defense3.guard_tick(lambda line: log("defense3 guard: " + line))
    # Ghosts no plan stands behind (destroyed scattered turrets): cancelled hourly (bin/robots stray).
    from . import robots
    robots.stray_tick(state, lambda line: log(line))


def part(name, fn, *args):
    """Run one part of the pass. A part that fails never stops the others. Each part's time
    goes to runtime/director-parts.json, so a slow pass names the part that made it slow."""
    began = time.time()
    try:
        return fn(*args), True
    except (Exception, SystemExit) as error:  # the server may be restarting; keep going
        log(f"error in {name}: {error!r}"[:400])
        return None, False
    finally:
        took = time.time() - began
        PARTS[name] = round(took, 2)
        if took > PASS_SLOW:
            log(f"slow part: {name} took {took:.0f} s")
        if name == "endgame":
            try:
                PARTS_FILE.write_text(json.dumps(PARTS))
            except OSError:
                pass


PARTS = {}
OUTPOST_ROUNDS = 8   # outpost passes (15 s each) in which every plan outside the base box is scanned once
OUTPOSTS_EVERY = 300 # seconds between two outpost scan passes while the world journal runs
MAP_EVERY = 1800     # seconds between two scans of the base while the world journal runs
LIVE_EVERY = 5       # seconds between two live syncs (world.sync_live: one strip of the base box each)
_threads = {}


def aside(name, fn, *args):
    """Run a slow part (map scan, perimeter) in its own thread, so the builders, guards and
    repairs are never held up by it: the main pass never waits. One run per part at a time."""
    import threading
    t = _threads.get(name)
    if t and t.is_alive():
        return
    t = threading.Thread(target=part, args=(name, fn) + args, name=name, daemon=True)
    _threads[name] = t
    t.start()
PARTS_FILE = ROOT / "runtime" / "director-parts.json"
PASS_SLOW = 10  # seconds: a pass of the director should take about one second


def main():
    import faulthandler, signal   # kill -USR1 <pid>: every thread's stack into director-stack.txt
    faulthandler.register(signal.SIGUSR1, file=open(ROOT / "runtime" / "logs" / "director-stack.txt", "a"), all_threads=True)
    once = sys.argv[1:] == ["once"]
    building = {}
    roster, stamp = {}, 0
    missing_since, known = {}, set()
    while True:
        try:
            mtime = ROSTER.stat().st_mtime
            if mtime != stamp:
                stamp = mtime  # a bad edit is reported once, not every second
                roster = load_roster()
                log(f"roster loaded: {len(roster)} workers")
        except (OSError, ValueError) as error:
            log(f"roster: {error}; keeping the last good one")
        result, ok = part("step", step, roster, missing_since, known)
        aside("routes", route.serve)   # long walks get their waypoints from world.db (agent/route.py)
        if ok:
            status, threats = result
        else:
            # The parts below need a true picture of the crew: ask again, plainly.
            status, ok = part("crew status", crew.status)
            threats = cache.get("threats", [])
        if ok:
            part("sentinel", watch, status, building)
        part("guard", guard, threats, building)
        part("defence", defence, building)
        aside("ammo", ammo, building)
        aside("wood", wood, building)
        aside("salvage", salvage, building)   # 50 s with ~1000 turrets: never holds up the foreman
        aside("watch", early_nests, building)
        if ok:
            part("foreman", foreman, status, building)
            part("returns", returns_room, status, building)
        part("research", research, building)
        part("frontier", robot_frontier, building)
        part("power", power, building)
        part("train fuel", train_fuel, building)
        aside("ties", power_ties, building)
        if PERIMETER_RING:
            aside("perimeter", perimeter, building)
        if ok:
            part("camera", camera, status, building, threats)
        aside("database", database, building)
        part("autopilot", autopilot_pass, status if ok else None, building)
        part("guards", guards_pass, status if ok else None, building)
        part("endgame", endgame, building)
        if once:
            return
        time.sleep(1 if not known else 2)
