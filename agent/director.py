"""Keep the crew staffed and working without anyone watching.

Runs as a long-lived process (a tmux window started by bin/up). Every second it:
  - re-reads config/roster.json when it changes and hands out any edited job;
  - respawns any rostered worker that is missing and hands it its standing job;
  - re-issues a job that stopped on an error;
  - sends home any worker that is off the roster and idle, after it stores its items;
  - builds the plans named in config/build-queue.json, round after round, as fast as the
    depots can pay for them (see build.py);
  - keeps the research queue full (see techplan.py);
  - keeps the local database of the game fresh (see world.py);
  - points the streamed player's remote view at whoever is building (lua/modules/camera.lua);
  - logs deaths and enemy sightings to runtime/logs/director.log.

Per-tick reactions (shooting back, running from enemies) live in lua/modules/crew.lua;
this process only handles what can wait a second.

  bin/director          run the loop
  bin/director once     do a single pass and print what it did
"""
import json
import sys
import time

from . import crew
from .paths import ROOT, RUNTIME

ROSTER = ROOT / "config" / "roster.json"
QUEUE = ROOT / "config" / "build-queue.json"  # plan names, built in this order
BUILDERS = 6
LOG = RUNTIME / "logs" / "director.log"
RESPAWN_DELAY = 20  # seconds a worker stays gone before being replaced
SAFE_DISTANCE = 45  # do not respawn into a fight
PLAYERS = {"Claude"}  # the streamed player is never dismissed
STREAMER = "Claude"   # whose screen is on the stream: its camera follows the work
DEPOTS = ROOT / "config" / "depots.json"  # where builders fetch and idle workers hand in items
stuck = {}
retiring = set()  # off-roster workers already told to hand in and leave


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


def step(roster, missing_since, known):
    status = crew.status()
    threats = json.loads(crew.call("threats") or "[]") or []
    if isinstance(threats, dict):  # an empty Lua table serialises as {}
        threats = []
    now = time.time()

    for name in known - set(status):
        log(f"{name} is gone")
    known.clear()
    known.update(status)

    for name, spec in roster.items():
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
            continue
        retiring.add(name)
        if worker.get("error") == "leave: still carrying items":
            if name not in stuck:
                log(f"{name} cannot hand in {worker.get('items')}: every return chest is full")
            if now - stuck.setdefault(name, now) < 60:
                continue  # try the chests again in a minute
            stuck[name] = now
        cmds, at = [], None
        for depot in returns():
            if depot["stand"] != at:
                at = depot["stand"]
                cmds.append({"type": "walk", "x": at[0], "y": at[1], "radius": 1})
            cmds.append({"type": "store", "x": depot["chest"][0], "y": depot["chest"][1], "skip": True})
        crew.order(name, cmds + [{"type": "leave"}], True)
        why = f" (stopped: {worker['error']})" if worker.get("error") else ""
        log(f"{name} has nothing to do{why}: storing items and leaving")

    if threats:
        log("enemies near: " + ", ".join(f"{t['count']} at {t['x']},{t['y']}" for t in threats))
    return status, threats


def foreman(status, state):
    """Work through config/build-queue.json: whenever no builder is out, send a team to
    build as much of the first unfinished plan as the depots can pay for."""
    from . import build
    now = time.time()
    if now < state.get("next", 0) or any(n in status for n in build.NAMES):
        return
    state["next"] = now + 20
    if not QUEUE.exists():
        return
    for name in json.loads(QUEUE.read_text(encoding="utf-8")):
        path = ROOT / "plans" / f"{name}.json"
        try:
            plan, info, jobs, left = build.prepare(path, workers=BUILDERS, partial=True)
        except SystemExit as problem:
            if state.get("problem") != str(problem):
                state["problem"] = str(problem)
                log(f"build {name}: {problem}")
            return
        placing = sum(len(part) for part, _, _ in jobs)
        if not placing and not left:
            continue  # this plan stands; look at the next one
        if placing < min(10, placing + left):
            return  # wait until the depots can pay for a worthwhile round
        build.start(jobs)
        log(f"build {name}: {len(jobs)} builders placing {placing}, {left} left for later")
        return


def camera(status, state):
    """Point the streamed player's remote view at the work: the busiest group of builders,
    or, when nobody builds, each part of the factory in turn. `bin/look` overrides it."""
    from . import build
    now = time.time()
    if now < state.get("camera", 0):
        return
    hold = RUNTIME / "camera.json"   # bin/look: Claude is looking at something itself
    if hold.exists() and now < json.loads(hold.read_text()).get("until", 0):
        return
    crewed = [(w["x"], w["y"]) for n, w in status.items() if n in build.NAMES and w.get("doing")]
    if crewed:
        # The builder with the most company within 30 tiles, and the middle of that group.
        def group(p):
            return [q for q in crewed if abs(q[0] - p[0]) + abs(q[1] - p[1]) < 30]
        best = max((group(p) for p in crewed), key=len)
        x, y = sum(p[0] for p in best) / len(best), sum(p[1] for p in best) / len(best)
        zoom, stay, glide = 0.6, 6, 150
    else:
        sights = state.get("sights")
        if not sights:
            sights = state["sights"] = []
            for path in sorted((ROOT / "plans").glob("*.json")):
                es = json.loads(path.read_text(encoding="utf-8"))["entities"]
                xs, ys = [e["x"] for e in es], [e["y"] for e in es]
                # Long plans are shown in screens of about 70 tiles.
                rows = max(1, round((max(ys) - min(ys)) / 60))
                cols = max(1, round((max(xs) - min(xs)) / 90))
                for i in range(cols):
                    for j in range(rows):
                        sights.append((min(xs) + (max(xs) - min(xs)) * (i + 0.5) / cols,
                                       min(ys) + (max(ys) - min(ys)) * (j + 0.5) / rows))
        state["sight"] = (state.get("sight", -1) + 1) % len(sights)
        (x, y), zoom, stay, glide = sights[state["sight"]], 0.45, 14, 240
    state["camera"] = now + stay
    crew.call("look", STREAMER, round(x, 1), round(y, 1), zoom, glide, module="camera")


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
    added, _ = techplan.fill_queue(techplan.fetch_tree())
    if added:
        log("research queued: " + ", ".join(added))


def power(state):
    """Every 30 s: look at the power plant (power.py) and queue the next power stage before a
    brown-out: second in the queue, or first when the plant is already at its limit."""
    from . import power as watchdog
    now = time.time()
    if now < state.get("power", 0):
        return
    state["power"] = now + 30
    w = watchdog.watch()
    news = (w["queue"], tuple(w["advice"]))
    if news != state.get("power_news"):
        state["power_news"] = news
        log(w["line"])
    if w["queue"]:
        queue = json.loads(QUEUE.read_text(encoding="utf-8")) if QUEUE.exists() else []
        if w["queue"] not in queue:
            queue.insert(0 if w["urgent"] else min(1, len(queue)), w["queue"])
            QUEUE.write_text(json.dumps(queue) + "\n", encoding="utf-8")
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
    if step["plan"] and step["plan"] not in queue:
        queue.insert(0, step["plan"])
        log(f"defence: queued {step['plan']} first ({step['why']})")
    if dropped or step["plan"]:
        QUEUE.write_text(json.dumps(queue, ensure_ascii=False) + "\n", encoding="utf-8")
    for n in dropped:
        log(f"defence: took {n} out of the build queue")
    added = threat.queue_research(step["research"])
    if added:
        log("defence research queued: " + ", ".join(added))
    for note in step["notes"]:
        if note not in state.setdefault("defence_notes", set()):
            state["defence_notes"].add(note)
            log("defence: " + note)


GUARDS = 60  # most automatic turret pairs standing at once


def guard(threats, state):
    """Nobody watches the base: every enemy group that reaches our buildings where no turret
    covers it gets two loaded gun turrets on the spot, as a plan at the head of the queue.
    The queue itself rebuilds what was lost: every built plan stays in it."""
    from . import rcon
    from .layout import Plan
    now = time.time()
    if not threats or now < state.get("guard", 0):
        return
    state["guard"] = now + 20
    spots = state.setdefault("guarded", [])
    for t in sorted(threats, key=lambda t: -t["count"]):
        x, y = round(t["x"]), round(t["y"])
        if any(abs(x - gx) + abs(y - gy) < 16 for gx, gy in spots):
            continue
        covered = rcon.lua('rcon.print(game.surfaces[1].count_entities_filtered{name="gun-turret", '
                           f'force="player", position={{{x}, {y}}}, radius=12}})').strip()
        spots.append((x, y))
        ours = rcon.lua('rcon.print(game.surfaces[1].count_entities_filtered{force="player", '
                        f'position={{{x}, {y}}}, radius=20, type={{"transport-belt", "mining-drill", "furnace", "assembling-machine", '
                        '"electric-pole", "boiler", "generator", "lab", "pipe", "inserter", "container"}}}})').strip()
        if covered not in ("0", "1") or not ours.isdigit() or int(ours) < 4:
            continue  # covered already, or only workers out in the wild (an assault)
        number = len(list((ROOT / "plans").glob("defense-auto-*.json"))) + 1
        if number > GUARDS:
            return
        plan = Plan(f"defense-auto-{number:02d}", f"Automatic guard: enemies reached our buildings at ({x},{y}).")
        placed = 0
        for r in range(2, 9):
            for dx, dy in ((r, 0), (-r, 0), (0, r), (0, -r), (r, r), (-r, -r), (r, -r), (-r, r)):
                if placed < 2 and plan.add("gun-turret", x + dx, y + dy, optional=True, put={"firearm-magazine": 20}):
                    placed += 1
        if not placed:
            continue
        plan.save()
        queue = json.loads(QUEUE.read_text(encoding="utf-8")) if QUEUE.exists() else []
        queue.insert(0, plan.name)
        QUEUE.write_text(json.dumps(queue) + "\n", encoding="utf-8")
        log(f"guard: {placed} turrets ordered at {x},{y} ({t['count']} enemies, no turret in reach)")
        return


def main():
    once = sys.argv[1:] == ["once"]
    building = {}
    roster, stamp = {}, 0
    missing_since, known = {}, set()
    while True:
        try:
            mtime = ROSTER.stat().st_mtime
            if mtime != stamp:
                roster, stamp = load_roster(), mtime
                log(f"roster loaded: {len(roster)} workers")
            status, threats = step(roster, missing_since, known)
            guard(threats, building)
            defence(building)
            foreman(status, building)
            research(building)
            power(building)
            camera(status, building)
            database(building)
        except Exception as error:  # the server may be restarting; keep going
            log(f"error: {error}")
        if once:
            return
        time.sleep(1 if not known else 2)
