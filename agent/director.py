"""Keep the crew staffed and working without anyone watching.

Runs as a long-lived process (a tmux window started by bin/up). Every second it:
  - re-reads config/roster.json when it changes and hands out any edited job;
  - respawns any rostered worker that is missing and hands it its standing job;
  - re-issues a job that stopped on an error;
  - sends home any worker that is off the roster and idle, after it stores its items;
  - builds the plans named in config/build-queue.json, several at a time, as fast as the
    depots can pay for them (see build.py), and writes that queue itself from the scheduler
    (see autopilot.py, docs/autopilot.md; hand edits go in config/queue-pins.json);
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
from .paths import ROOT, RUNTIME, write_atomic

ROSTER = ROOT / "config" / "roster.json"
QUEUE = ROOT / "config" / "build-queue.json"  # plan names, built in this order
# Sizes are proportions, not fixed counts (the user's rule of 2026-12-19): the crew is as
# large as the builder names allow and the server keeps up with (crew_size); a plan gets a
# share of it; as many plans are built at once as the depots pay for.
ENTITIES_PER_BUILDER = 8   # build.arrange gives a builder at least this many entities a round
HOME = (5, -16)           # build.SPAWN: where the depots are
HOLD = 90         # seconds a team's depot takes stay reserved (until it has fetched them)
PINS = ROOT / "config" / "queue-pins.json"   # "builder": "robots" hands plans to agent/robots.py
LOG = RUNTIME / "logs" / "director.log"
RESPAWN_DELAY = 20  # seconds a worker stays gone before being replaced
SAFE_DISTANCE = 45  # do not respawn into a fight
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
    near_home = math.dist(here, handin.HOME) < 150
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
            crew.order(name, spec["job"], loop=True)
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
        retiring.add(name)
        cmds = way_home(name, worker, retire.setdefault(name, {"since": now, "tries": 0, "next": 0}), now)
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


def stands_now(stands, now):
    return {n for n, (_, at) in stands.items() if now - at < STANDS}


def plan_centre(name):
    """Mean position of a plan's entities (cached by file time), or None."""
    path = ROOT / "plans" / f"{name}.json"
    try:
        stamp = path.stat().st_mtime
    except OSError:
        return None
    got = cache.get(("centre", name))
    if got and got[0] == stamp:
        return got[1]
    try:
        es = [e for e in json.loads(path.read_text(encoding="utf-8")).get("entities") or [] if "x" in e]
    except (OSError, ValueError):
        es = []
    centre = (sum(e["x"] for e in es) / len(es), sum(e["y"] for e in es) / len(es)) if es else None
    cache[("centre", name)] = (stamp, centre)
    return centre


WHY_EVERY = 60       # seconds between two 'nothing sent' explanations
ALLOCATE_EVERY = 15   # seconds a schedule.allocation (about 0.4 s, no RCON) is used for


def allocation(state, now, room):
    """schedule.allocation for `room` free builders: {"builders": {plan: n}, "plans": {plan:
    {item: n}}, "urgent", "weights", "short"}; renewed every ALLOCATE_EVERY seconds and
    when the free builders changed by half. None when it fails (the queue is used then)."""
    got = state.get("alloc")
    if got and now - got[0] < ALLOCATE_EVERY and abs(got[1] - room) <= room / 2:
        return got[2]
    try:
        from . import schedule
        alloc = schedule.allocation(builders=room)
    except (Exception, SystemExit) as error:
        if not cache.get("alloc_warned"):
            cache["alloc_warned"] = True
            log(f"build: schedule.allocation failed ({error!r}); building from the queue"[:300])
        alloc = None
    state["alloc"] = (now, room, alloc)
    return alloc


def builder_shares(names, afford, room, cap):
    """{plan: builders} for this pass: the free builders split over the plans in proportion to
    the work each has: the entities the depots paid for when it was last surveyed, longer the
    farther it lies from home (walking
    takes the builders' time: 1 + its distance over the factory's radius). A plan the depots
    cannot pay for gets no team (foreman) and blocks nobody. A plan with nothing known is left
    out: the foreman offers it every free builder and build.arrange gives it one per
    ENTITIES_PER_BUILDER entities it can pay for."""
    from . import extent
    if not names or room <= 0:
        return {}
    try:
        radius = extent.extent()["radius"]
    except (Exception, SystemExit):
        radius = 1000.0
    weights = {}
    for n in names:
        work = afford.get(n)
        if not work:
            continue   # not surveyed yet, or starved last time: it takes what its survey shows it can use (shares.get)
        c = plan_centre(n)
        far = 1 + (math.dist(c, HOME) / radius if c else 0)
        weights[n] = work * far
    total = sum(weights.values()) or 1
    return {n: max(1, math.ceil(room * w / total)) for n, w in weights.items()}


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
    """Work through config/build-queue.json in order, as many plans at a time as the depots
    can pay for: every plan with something affordable to place gets a team (builder_shares,
    crew_size in all). Several teams are sent in one pass;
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
    if now < state.get("next", 0) or not QUEUE.exists():
        return account(state, status, out, now, state.get("build_limit"))
    state["next"] = now + PASS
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
            cap = min(cap, perf.allow("builder", len(busy)))
    except (Exception, SystemExit):
        pass
    active = {out[n]["plan"] for n in busy}
    room = min(len(build.NAMES) - here, cap - len(busy))
    if ups is not None and ups < UPS_MIN:
        return account(state, status, out, now, f"server health ({ups:g} UPS)")
    if room <= 0:
        return account(state, status, out, now, f"builders ({len(busy)} of {cap} out)")
    queue = json.loads(QUEUE.read_text(encoding="utf-8"))
    held = state.setdefault("held", [])   # [(until, takes)] of the teams sent a moment ago
    held[:] = [h for h in held if h[0] > now]
    taken = Counter()
    for _, takes in held:
        taken.update(takes)
    stands, skip, starved = state.setdefault("stands", {}), state.setdefault("skip", {}), state.setdefault("starved", {})
    started, sent, short, deadline = 0, 0, 0, time.time() + SURVEYS
    alloc = allocation(state, now, room)
    budgets = {}
    done = state.setdefault("surveys", 0)
    if alloc:
        # No queue order: every plan the scheduler gave materials is built at once (urgent first
        # when builders are scarce), each with its builders and drawing at most its share.
        weights = alloc.get("weights") or {}
        planned = alloc.get("builders") or {}
        order = [n for n in alloc.get("urgent") or [] if n in planned]
        order += sorted((n for n in planned if n not in order), key=lambda n: -weights.get(n, 0))
        order = [n for n in order if n not in active and skip.get(n, 0) <= now]
        # The scheduler's per-plan material shares are not used as caps: split over 50 plans
        # they left every plan short of a worthwhile round and nothing was built (23:03-23:15,
        # 1,600 iron and 8,000 copper in the depots). Plans draw in weight order instead, each
        # planned on what the plans before it took (`taken`).
        shares = dict(planned)
        short += len(alloc.get("short") or {})
    else:
        order = [n for n in queue if n not in active and skip.get(n, 0) <= now]
        shares = builder_shares([n for n in order if starved.get(n, 0) <= done and n not in stands_now(stands, now)],
                                state.setdefault("afford", {}), room, cap)
    why = {}   # plan -> why this pass did not send it (logged every WHY_EVERY seconds)
    for name in order:
        if room <= 0:
            break
        if starved.get(name, 0) > state["surveys"]:
            short += 1
            why[name] = f"starved for {starved[name] - state['surveys']} more surveys"
            continue
        path = ROOT / "plans" / f"{name}.json"
        try:
            stamp = path.stat().st_mtime
            seen = stands.get(name)
            if seen and seen[0] == stamp and now - seen[1] < STANDS:
                why[name] = "stands"
                continue
            if time.time() > deadline:
                why[name] = "survey time over"
                break   # the next pass goes on: what was looked at is remembered (stands, starved, active)
            floor = None if name.startswith(EXEMPT) else depot_floor()
            state["surveys"] += 1
            plan, info, jobs, left = team_prepare(path, min(shares.get(name, room), room), taken, floor, budgets.get(name))
        except (SystemExit, OSError, ValueError, KeyError, RuntimeError) as problem:
            if failure(name, problem, state, now):
                log(f"build {name}: {' '.join(str(problem).split())[:300]}")
            continue  # the plans behind it are not held up
        placing = sum(len(part) for part, _, _ in jobs)
        state.setdefault("afford", {})[name] = placing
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
        if placing < min(10, placing + left):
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
    short += sum(1 for n in active if state.get("lefts", {}).get(n))
    skipped = [n for n in ((alloc or {}).get("builders") or {}) if skip.get(n, 0) > now]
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
    """Keep runtime/world.db fresh: live tables every 15 s, the map every 2 minutes,
    recipes and technologies whenever the research changes."""
    from . import world
    now = time.time()
    if now < state.get("db", 0):
        return
    state["db"] = now + 15
    db = world.connect()
    world.sync_live(db)
    current = db.execute("select value from meta where key = 'research'").fetchone()
    if current and current[0] != state.get("db_research"):
        if "db_research" in state:
            state["sched_next"] = 0   # research moved on: the scheduler looks at the order again
            state.setdefault("sched_why", f"research is now {current[0]}")
        state["db_research"] = current[0]
        world.sync_static(db)
    if now >= state.get("db_map", 0):
        state["db_map"] = now + 120
        world.scan()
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
    if pipeline() != "robots":
        return
    from . import robots
    if not robots.techs().get("construction-robotics", {}).get("done"):
        return
    pending = [q for q in (ROOT / "plans").glob("robots-ring-*.json") if q.stem not in state.get("stands", {})]
    if not pending:
        robots.frontier(save=True, quiet=True)
        log("robots: the next roboport ring is laid out")


def power(state):
    """Every 30 s: look at the power plant (power.py) and queue the next power stage before a
    brown-out: second in the queue, or first when the plant is already at its limit."""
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
    if w["queue"]:
        queue = json.loads(QUEUE.read_text(encoding="utf-8")) if QUEUE.exists() else []
        if w["queue"] not in queue:
            queue.insert(0 if w["urgent"] else min(1, len(queue)), w["queue"])
            write_atomic(QUEUE, json.dumps(queue, ensure_ascii=False) + "\n")
            if w["urgent"]:
                forced(w["queue"], w["why"])
            log(f"power: queued {w['queue']}" + (" first" if w["urgent"] else "") + f" ({w['why']})")


def defence(state):
    """Every minute: queue the defence plan and the research that agent/threat.py `escalate`
    asks for (docs/defense.md). The plan goes to the front of the build queue; plans it says
    are blocked leave the queue."""
    from . import threat
    now = time.time()
    if now < state.get("defence", 0):
        return
    state["defence"] = now + 60
    step = threat.escalate()
    queue = json.loads(QUEUE.read_text(encoding="utf-8")) if QUEUE.exists() else []
    dropped = [n for n in step["drop"] if n in queue]
    queue = [n for n in queue if n not in dropped]
    changed = bool(dropped)
    if step["plan"] and step["plan"] not in queue:
        # Not ahead of the plan it hangs off (its ammo line): right behind it.
        from . import defense
        after = defense.meta_of(step["plan"]).get("after", [])
        at = max([queue.index(a) + 1 for a in after if a in queue], default=0)
        queue.insert(at, step["plan"])
        changed = True
        if at == 0:
            forced(step["plan"], step["why"])
        log(f"defence: queued {step['plan']} {'first' if at == 0 else 'behind ' + queue[at - 1]} ({step['why']})")
    if changed:
        write_atomic(QUEUE, json.dumps(queue, ensure_ascii=False) + "\n")
    for n in step["drop"]:
        forced(n, drop=True)
    for n in dropped:
        log(f"defence: took {n} out of the build queue")
    state["defence_last"] = list(step["notes"])
    from . import techplan
    added = threat.queue_research(step["research"], techplan.QUEUE_SIZE)  # one queue length for both (review 13)
    if added:
        log("defence research queued: " + ", ".join(added))
    for note in step["notes"]:
        if note not in state.setdefault("defence_notes", set()):
            state["defence_notes"].add(note)
            log("defence: " + note)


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
                ROSTER.write_text(json.dumps(new, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
                log("ammo: hauler loops updated")
    except (Exception, SystemExit) as error:  # never stops the loop
        log(f"error in ammo: {error!r}")


GUARD_SPACING = 128   # tiles of the factory's outline (a circle of extent radius) per automatic guard pair at most


def guard_spot(x, y, why, state, least=4):
    """Two loaded gun turrets at x,y unless turrets cover it already: a plan at the head of
    the build queue (it stays there, so the foreman rebuilds it). Returns the plan's path, or
    None. `least`: how many of our buildings must stand within 20 tiles."""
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
    queue = json.loads(QUEUE.read_text(encoding="utf-8")) if QUEUE.exists() else []
    queue.insert(0, plan.name)
    write_atomic(QUEUE, json.dumps(queue, ensure_ascii=False) + "\n")
    forced(plan.name, why)
    log(f"guard: {placed} turrets ordered at {x},{y} ({why}, no turret in reach)")
    return path


def guard(threats, state):
    """Nobody watches the base: every enemy group that reaches our buildings where no turret
    covers it gets two loaded gun turrets on the spot, as a plan at the head of the queue.
    The queue itself rebuilds what was lost: every built plan stays in it. (The sentinel orders
    the same where something was destroyed or damaged, and has it built at once.)"""
    now = time.time()
    if not threats or now < state.get("guard", 0):
        return
    state["guard"] = now + 20
    for t in sorted(threats, key=lambda t: -t["count"]):
        if guard_spot(t["x"], t["y"], f"{t['count']} enemies", state):
            return


def forced(name, why="", drop=False):
    """Tell the scheduler (agent/autopilot.py) that a plan was put first, or taken out, on
    purpose: its next pass keeps it so."""
    try:
        from . import autopilot
        autopilot.drop(name) if drop else autopilot.force(name, why)
    except Exception as error:
        log(f"error in forced: {error!r}"[:300])


def perimeter(state):
    """Every 5 minutes: the turret ring around the factory outline (agent/perimeter.py). Ring
    sectors that face a hot nest go second in the queue. Outgrown turrets (inside the ring, others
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
    if hot:
        queue = json.loads(QUEUE.read_text(encoding="utf-8")) if QUEUE.exists() else []
        new = [p for p in hot if p not in queue]
        if new:
            queue[1:1] = new
            write_atomic(QUEUE, json.dumps(queue, ensure_ascii=False) + "\n")
            for p in new:
                forced(p, "faces a hot nest")
            log("perimeter: queued second (hot nest): " + ", ".join(new))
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
OUTPOST_ROUNDS = 8   # database passes (15 s each) in which every plan outside the base box is scanned once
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
        part("ammo", ammo, building)
        if ok:
            part("foreman", foreman, status, building)
            part("returns", returns_room, status, building)
        part("research", research, building)
        part("frontier", robot_frontier, building)
        part("power", power, building)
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
