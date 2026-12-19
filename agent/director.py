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
import sys
import time

from . import crew
from .paths import ROOT, RUNTIME, write_atomic

ROSTER = ROOT / "config" / "roster.json"
QUEUE = ROOT / "config" / "build-queue.json"  # plan names, built in this order
BUILDERS = 8      # most builders on one plan in one round
TEAMS = 4         # plans built at the same time
CREW = 24         # builders out at once at most (build.NAMES holds as many names)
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


def way_home(name, worker, r, now):
    """Commands that take a finished worker home, or None to wait. A worker with nothing in
    its hands just leaves. Otherwise it hands in at the return chests; when that walk fails it
    starts from the next chest, then makes for the nearest chests from wherever it can reach
    them, and after three failures it tries again only once a minute (never in a fast loop)."""
    if now < r["next"]:
        return None
    error = worker.get("error")
    if not worker.get("items") and error != "leave: still carrying items":
        if not r.get("bare"):
            r["bare"] = True
            log(f"{name} has nothing to do" + (f" (stopped: {error})" if error else "") + ": leaving")
        r["next"] = now + 5
        return [{"type": "leave"}]
    if error == "leave: still carrying items" and not r.get("full"):
        r["full"] = True
        r["next"] = now + 60  # try the chests again in a minute
        log(f"{name} cannot hand in {worker.get('items')}: every return chest is full")
        return None
    tries = r["tries"]
    r["tries"] += 1
    if tries >= 3:
        r["next"] = now + 60
    depots = returns()
    cmds, at = [], None
    if tries % 3 == 2:
        # From wherever it gets within reach of a chest: the nearest chests first.
        depots.sort(key=lambda d: math.dist(d["chest"], (worker["x"], worker["y"])))
        for depot in depots[:4]:
            cmds.append({"type": "walk", "x": depot["chest"][0], "y": depot["chest"][1], "radius": 6})
            cmds.append({"type": "store", "x": depot["chest"][0], "y": depot["chest"][1], "skip": True})
        how = "storing in the nearest chests and leaving"
    else:
        stands = []
        for depot in depots:
            if depot["stand"] not in stands:
                stands.append(depot["stand"])
        if tries % 3 == 1 and len(stands) > 1:
            first = stands[1]  # another approach: start at the next return chest
            depots = [d for d in depots if d["stand"] == first] + [d for d in depots if d["stand"] != first]
        for depot in depots:
            if depot["stand"] != at:
                at = depot["stand"]
                cmds.append({"type": "walk", "x": at[0], "y": at[1], "radius": 1})
            cmds.append({"type": "store", "x": depot["chest"][0], "y": depot["chest"][1], "skip": True})
        how = "trying the next return chest" if tries % 3 == 1 else "storing items and leaving"
    why = f" (stopped: {error})" if error else ""
    log(f"{name} has nothing to do{why}: {how}" + (f" (try {tries + 1})" if tries else ""))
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
STARVED = 60  # seconds a plan short of materials holds up the plans behind it (was 300: three such plans idled everyone for 15 minutes)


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


def team_prepare(path, workers, taken=None):
    """(plan, info, jobs, left) for one team, from the pipeline in charge. `taken`: what the
    teams sent a moment ago take from the depots {(chest, item): n}; this team plans without it."""
    from . import build
    if pipeline() == "robots":
        from . import robots
        return robots.prepare(path, workers=workers, partial=True)
    if taken:
        return build.prepare(path, workers=workers, partial=True, taken=taken)
    return build.prepare(path, workers=workers, partial=True)


def team_start(plan, jobs):
    from . import build
    if pipeline() == "robots" and isinstance(plan, dict) and ("_ghost" in plan or "_pending" in plan):
        from . import robots
        return robots.start(plan, jobs)
    return build.start(jobs)


def foreman(status, state):
    """Work through config/build-queue.json in order, several plans at a time: up to TEAMS
    plans each get a team (at most BUILDERS on one plan, CREW in all), one new team every 20 s
    so the depot stands do not jam. A team's takes stay reserved for HOLD seconds: the next
    plan is planned on what is left, so a plan further down never takes what a plan before it
    was promised. A plan that cannot pay for a worthwhile round holds the plans behind it back
    for STARVED seconds (running teams go on). A plan that fails twice the same way sits out
    for ten minutes; the plans behind it go on."""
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
    # A builder that has not got home a minute after finishing no longer holds anything up.
    busy = [n for n in build.NAMES if n in status
            and not (n in retire and now - retire[n]["since"] > RETIRE_GRACE)]
    if any(n not in out for n in busy):
        return  # builders somebody else sent (bin/build, or before a restart): wait for them
    if now < state.get("next", 0) or not QUEUE.exists():
        return
    room = min(sum(1 for n in build.NAMES if n not in status), CREW - len(busy))
    active = {out[n]["plan"] for n in busy if not out[n]["failed"]}
    if room <= 0 or len(active) >= TEAMS:
        return
    queue = json.loads(QUEUE.read_text(encoding="utf-8"))
    state["next"] = now + 20
    held = state.setdefault("held", [])   # [(until, takes)] of the teams sent a moment ago
    held[:] = [h for h in held if h[0] > now]
    taken = Counter()
    for _, takes in held:
        taken.update(takes)
    stands, skip, starved = state.setdefault("stands", {}), state.setdefault("skip", {}), state.setdefault("starved", {})
    for name in queue:
        if name in active or skip.get(name, 0) > now:
            continue
        path = ROOT / "plans" / f"{name}.json"
        try:
            stamp = path.stat().st_mtime
            seen = stands.get(name)
            if seen and seen[0] == stamp and now - seen[1] < STANDS:
                continue
            plan, info, jobs, left = team_prepare(path, min(BUILDERS, room), taken)
        except (SystemExit, OSError, ValueError, KeyError, RuntimeError) as problem:
            if failure(name, problem, state, now):
                log(f"build {name}: {' '.join(str(problem).split())[:300]}")
            continue  # the plans behind it are not held up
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
        if placing < min(10, placing + left):
            # Wait until the depots can pay for a worthwhile round; but not for ever.
            since = starved.setdefault(name, now)
            if now - since < STARVED:
                return
            if since > 0:
                starved[name] = -1  # logged
                log(f"build {name}: waiting for materials for {STARVED // 60} minutes; the plans behind it go on")
            continue
        starved.pop(name, None)
        state.setdefault("unfinished", set()).add(name)
        try:
            names = team_start(plan, jobs)
        except SystemExit as problem:
            log(f"build {name}: {' '.join(str(problem).split())[:300]}")
            return
        state["round"] = state.get("round", 0) + 1
        for n in names:
            out[n] = {"plan": name, "round": state["round"], "failed": False}
        takes = Counter()
        for _, kit, _ in jobs:
            takes.update(getattr(kit, "takes", None) or {})
        if takes:
            held.append((now + HOLD, takes))
        log(f"build {name}: {len(jobs)} builders placing {placing}, {left} left for later"
            + (f" ({len(active) + 1} plans at once)" if active else ""))
        return  # one new team a pass: the next plan is looked at in 20 s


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
    db.close()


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
        if entries:
            roster = load_roster()
            new = {n: spec for n, spec in roster.items() if n not in quartermaster.HAULERS or n in entries}
            new.update(entries)
            if new != roster:
                ROSTER.write_text(json.dumps(new, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
                log("ammo: hauler loops updated")
    except (Exception, SystemExit) as error:  # never stops the loop
        log(f"error in ammo: {error!r}")


GUARDS = 60  # most automatic turret pairs standing at once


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
    if number > GUARDS:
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
    """Run one part of the pass. A part that fails never stops the others."""
    try:
        return fn(*args), True
    except (Exception, SystemExit) as error:  # the server may be restarting; keep going
        log(f"error in {name}: {error!r}"[:400])
        return None, False


def main():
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
        part("research", research, building)
        part("frontier", robot_frontier, building)
        part("power", power, building)
        part("perimeter", perimeter, building)
        if ok:
            part("camera", camera, status, building, threats)
        part("database", database, building)
        part("autopilot", autopilot_pass, status if ok else None, building)
        part("guards", guards_pass, status if ok else None, building)
        part("endgame", endgame, building)
        if once:
            return
        time.sleep(1 if not known else 2)
