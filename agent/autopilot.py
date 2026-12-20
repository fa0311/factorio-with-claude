"""The director's autopilot: what the operator used to do by hand (docs/autopilot.md).

  schedule   run agent/schedule.py every few minutes and on events (the builders follow its
             allocation, which takes config/queue-pins.json and the forced plans through
             `wanted`); write runtime/allocation.json, runtime/budget.json and, for readers
             only (status, narrator, mall, robots), the order as config/build-queue.json
  heal       a plan that fails to place: take away the inserters that litter an empty spot
             ("blocked at"), or regenerate the plan with its generator after a fresh scan
  assault    start and stop `bin/assault campaign` as a child, by budget and threat
  milestones one-off actions no plan does: trigger technologies, the rocket launch
  state      runtime/autopilot.json for bin/status, runtime/director-heartbeat for bin/watchdog

Called from agent/director.py once a pass (`tick`); every part keeps its own timer and a part
that fails never stops the others. Nothing here makes a heavy RCON call.
"""
import json
import os
import re
import signal
import subprocess
import time

from . import attention
from .paths import ROOT, RUNTIME, write_atomic

PINS = ROOT / "config" / "queue-pins.json"
QUEUE = ROOT / "config" / "build-queue.json"
PLANS = ROOT / "plans"
STATE = RUNTIME / "autopilot.json"
FORCED = RUNTIME / "queue-forced.json"
MILESTONES = RUNTIME / "milestones.json"
HEARTBEAT = RUNTIME / "director-heartbeat"
HEAL_DIR = RUNTIME / "heal"
HEAL_LOG = RUNTIME / "logs" / "heal.log"
ASSAULT_LOG = RUNTIME / "logs" / "assault.log"
ASSAULT_OUT = RUNTIME / "logs" / "assault-campaign.out"
NESTS = RUNTIME / "threat-nests.json"
ASSAULT_STATE = RUNTIME / "assault-manager.json"

EVERY = 180          # seconds between two scheduler passes without an event
SOONEST = 20         # and never two passes closer than this
FORCE_FOR = 2 * 3600 # a plan defence or power put first stays first this long, or until it stands
DROP_FOR = 600       # a plan defence took out stays out this long (defence renews it every minute)
HEAL_AGAIN = 2 * 3600  # a plan is regenerated once in this time; a second failure goes to the operator
HEAL_TIMEOUT = 600
ASSAULT_REACH = 2    # chunks between a nest and the pollution cloud (bin/assault campaign --reach)
ASSAULT_REST = 20 * 60   # seconds between two campaigns
ASSAULT_REST_BAD = 60 * 60  # after a campaign that cleared nothing


def _json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


# --- pins and the merge ----------------------------------------------------------------------

def read_pins():
    """config/queue-pins.json, {} when there is none. A file that does not parse returns
    {"manual": True, "_error": ...}: the queue is left alone until the operator fixes it."""
    try:
        pins = json.loads(PINS.read_text(encoding="utf-8"))
        if not isinstance(pins, dict):
            raise ValueError("not an object")
        return pins
    except OSError:
        return {}
    except ValueError as error:
        return {"manual": True, "_error": str(error)}


def held_at(x, y, pins=None):
    """Does (x, y) lie in a hold_area of the pins? Nothing of ours walks there: builders
    (agent/schedule.py), rescue workers, ammunition haulers, salvage."""
    for a in (read_pins() if pins is None else pins).get("hold_area") or []:
        if a[0] <= x <= a[2] and a[1] <= y <= a[3]:
            return True
    return False


def merge(order, pins=None, forced=(), dropped=(), known=None, urgent=()):
    """The queue to write: the scheduler's order with the operator's pins and the automatic
    insertions applied.

      pins["first"]   plans built before everything else, in this order
      pins["after"]   {anchor: [plans]}: those plans right after the anchor plan
      pins["hold"]    plans never queued (wins over everything)
      forced          plans defence, power or the guard put first (after the pinned ones)
      dropped         plans defence took out for now
      known           names that have a plan file (others are ignored); None = any
      urgent          plans the scheduler found under attack (and their defence): before the pins

    A pinned plan is queued even when the scheduler left it out."""
    pins = pins or {}
    hold = set(pins.get("hold") or []) | set(dropped)

    def ok(n):
        return n not in hold and (known is None or n in known)
    head = []
    for n in list(urgent) + list(pins.get("first") or []) + list(forced):
        if n not in head and ok(n):
            head.append(n)
    after = {a: [n for n in names if ok(n) and n not in head] for a, names in (pins.get("after") or {}).items()}
    moved = {n for names in after.values() for n in names}
    out = head + [n for n in order if n not in head and n not in moved and ok(n)]
    for anchor, names in after.items():
        names = [n for i, n in enumerate(names) if n not in names[:i] and n not in out]
        at = out.index(anchor) + 1 if anchor in out else len(out)
        out[at:at] = names
    return out


def _forced():
    data = _json(FORCED, {})
    return data.get("forced", {}), data.get("dropped", {})


def wanted(pins=None, now=None):
    """What the operator and the director's parts asked for, as the scheduler takes it:
    {"admit": plans taken in even when config/plan-graph.json does not list them,
     "urgent": plans built before the rest (pins "first", then urgent forced ones),
     "hold": plans never built (pins "hold")}. config/build-queue.json plays no part."""
    pins = read_pins() if pins is None else pins
    now = time.time() if now is None else now
    forced, _ = _forced()
    live = {n: f for n, f in forced.items() if f.get("until", 0) > now}
    first = [n for n in pins.get("first") or [] if isinstance(n, str)]
    after = [n for names in (pins.get("after") or {}).values() for n in names if isinstance(n, str)]
    urgent = list(dict.fromkeys(first + [n for n, f in live.items() if f.get("urgent", True)]))
    hold = {n for n in pins.get("hold") or [] if isinstance(n, str)}
    return {"admit": set(first) | set(after) | set(live), "urgent": [n for n in urgent if n not in hold], "hold": hold}


def force(name, why="", urgent=True):
    """Power, the guard, the perimeter and the return chests call this for a plan they want:
    the scheduler takes it in (even one not in config/plan-graph.json) and, when `urgent`,
    builds it before the rest (schedule.assess), until it stands or FORCE_FOR runs out."""
    forced, dropped = _forced()
    forced[name] = {"until": int(time.time()) + FORCE_FOR, "why": why, "urgent": bool(urgent)}
    dropped.pop(name, None)
    write_atomic(FORCED, json.dumps({"forced": forced, "dropped": dropped}, ensure_ascii=False) + "\n")


def drop(name):
    """Defence took a plan out of the queue: the scheduler does not put it back for a while."""
    forced, dropped = _forced()
    forced.pop(name, None)
    dropped[name] = int(time.time()) + DROP_FOR
    write_atomic(FORCED, json.dumps({"forced": forced, "dropped": dropped}, ensure_ascii=False) + "\n")


# --- the scheduler pass ----------------------------------------------------------------------

def plans_stamp():
    try:
        return tuple(sorted((p.name, p.stat().st_mtime_ns) for p in PLANS.glob("*.json")))
    except OSError:
        return ()


def wake(state, why):
    """An event: the scheduler runs in the next pass (not more often than SOONEST)."""
    state["sched_next"] = 0
    state.setdefault("sched_why", why)


def schedule_pass(state, log):
    from . import schedule
    now = time.time()
    if now >= state.get("sched_stamp_at", 0):
        state["sched_stamp_at"] = now + 10
        stamp = plans_stamp()
        if stamp != state.get("sched_stamp"):
            if "sched_stamp" in state:
                wake(state, "a plan file changed")
            state["sched_stamp"] = stamp
    try:
        pins_at = PINS.stat().st_mtime_ns
    except OSError:
        pins_at = 0
    if pins_at != state.get("pins_at"):
        state["pins_at"] = pins_at
        wake(state, "queue-pins.json changed")
    if now < state.get("sched_next", 0) or now < state.get("sched_last", 0) + SOONEST:
        return
    why = state.pop("sched_why", "timer")
    state["sched_next"], state["sched_last"] = now + EVERY, now
    world, graph, plans = schedule.load()
    try:
        inc = schedule.income(world, graph, plans)
        pins = read_pins()
        a = schedule.assess(world, graph, plans, inc, pins=pins)
        order = a["order"]
        forced, dropped = _forced()
        live = [n for n, f in forced.items() if n in plans and plans[n].missing and f["until"] > now]
        out = [n for n, until in dropped.items() if until > now]
        if set(live) != set(forced) or set(out) != set(dropped):
            write_atomic(FORCED, json.dumps({"forced": {n: forced[n] for n in live},
                                             "dropped": {n: dropped[n] for n in out}}, ensure_ascii=False) + "\n")
        current = _json(QUEUE, [])
        new = merge(order, pins, [n for n in live if forced[n].get("urgent", True)], out, set(plans), urgent=a["urgent"])
        manual = bool(pins.get("manual"))
        if pins.get("_error"):
            attention.note("director", "pins", f"config/queue-pins.json does not parse ({pins['_error']}): "
                           "the build queue is not updated until it does", "python3 -m json.tool config/queue-pins.json")
        else:
            attention.clear("director", "pins")
        changed = False
        if not manual and new != current:
            write_atomic(QUEUE, json.dumps(new, ensure_ascii=False) + "\n")
            changed = True
            added, gone = [n for n in new if n not in current], [n for n in current if n not in new]
            log(f"schedule ({why}): queue rewritten" + (f", in: {', '.join(added)}" if added else "")
                + (f", out: {', '.join(gone)}" if gone else "") + ("" if added or gone else ", order changed")
                + f"; next: {', '.join([n for n in new if plans[n].missing][:3]) or '-'}")
        write_atomic(schedule.BUDGET, json.dumps(schedule.budget(world, graph, plans, inc), ensure_ascii=False, indent=1) + "\n")
        # Parallel building: weights and each plan's share of the depots (schedule.allocation);
        # plans held by the gate, for bin/perimeter and the defence agent (a held plan is not queued).
        alloc = schedule.allocation(world, graph, plans, a)
        write_atomic(schedule.ALLOCATION, json.dumps(alloc, ensure_ascii=False, indent=1) + "\n")
        write_atomic(schedule.HELD, json.dumps({"time": int(now), "held": a["held"], "idle": a["idle"],
                                                "exposed": a["exposed"]}, ensure_ascii=False, indent=1) + "\n")
        state["sched"] = {"time": int(now), "why": why, "changed": changed, "manual": manual,
                          "pinned": {k: pins.get(k) for k in ("first", "after", "hold") if pins.get(k)},
                          "forced": live, "dropped": out}
        stalls(state, world, plans, new)
        triggers(state, log, world, plans)
        silo = [k for k, n in world.ent.items() if n == "rocket-silo"]
        state["silo"] = (silo[0][0] / 2, silo[0][1] / 2) if silo else None
    finally:
        world.db.close()


def stalls(state, world, plans, queue):
    """Things the queue cannot fix by itself go to runtime/attention.json."""
    from . import schedule
    now = time.time()
    stuck = schedule.read_log()[0]
    for name, why in stuck.items():
        if name in queue:
            attention.note("director", f"stuck:{name}", f"builders keep failing on {name}: {why}",
                           f"bin/build check plans/{name}.json --partial")
    for item in attention.items():
        if item["source"] == "director" and item["id"].startswith("stuck:") and item["id"][6:] not in stuck:
            attention.clear("director", item["id"])
        # A plan that stands whole needs no operator (radar-1, returns-1/3, blue-labs stood
        # for hours while their "cannot be placed" items stayed listed).
        if item["source"] == "director" and item["id"].startswith("build:"):
            p = plans.get(item["id"][6:])
            if p is not None and not p.missing:
                attention.clear("director", item["id"])
    row = world.db.execute("select value from meta where key = 'research'").fetchone()
    idle = not row or row[0] in ("", "-", "none", "nil", None)
    since = state.setdefault("research_idle", now) if idle else state.pop("research_idle", None)
    if idle and now - since > 300:
        attention.note("director", "research", "nothing is being researched for 5 minutes and the director could not queue anything",
                       "bin/techplan")
    elif not idle:
        attention.clear("director", "research")


# --- self-healing ----------------------------------------------------------------------------

# Plan name pattern -> the command that regenerates it ({name} = the plan, {group} = the
# pattern's first group), and the plans the command rewrites (a pattern; None = only this plan). First match wins.
GENERATORS = [
    (r"(iron-1|coal-1|power-2|copper-1|factory|iron-2)", ["bin/plan", "{name}", "-q"], None),
    (r"mine-(iron|copper|stone)-\d+", ["bin/mining", "{name}", "-q"], None),
    (r"(steel|brick)-\d+", ["bin/smelting", "{name}", "-q"], None),
    (r"blue-.+", ["bin/blue", "all", "-q"], r"blue-.+"),
    (r"(purple|yellow)-.+", ["bin/late", "stage1", "-q"], r"(purple|yellow)-.+"),
    (r"late2-.+", ["bin/late", "stage2", "-q"], r"late2-.+"),
    (r"(oil-refinery-2|oil2-.+)", ["bin/oil2", "{name}", "-q"], None),
    (r"oil-(refinery|chemistry)", ["bin/oil", "oil-refinery", "-q"], r"oil-(refinery|chemistry)"),
    (r"oil-(east|water|advanced)", ["bin/oil", "{name}", "-q"], None),
    (r"oil-west", ["bin/oil-west", "-q"], None),
    (r"rocket-(satellite|crack|pad)", ["bin/rocket", "stage2", "-q"], r"rocket-(satellite|crack|pad)"),
    (r"rocket-.+", ["bin/rocket", "stage1", "-q"], r"rocket-(?!satellite|crack|pad).+"),
    (r"power-[345]", ["bin/power", "{name}", "-q"], None),
    (r"(east-iron-\d+|coal-2-.+|coal-nw-\d+)", ["bin/outposts", "{name}", "-q"], None),
    (r"defense-g-(.+)", ["bin/defense", "guard", "{group}"], None),
    (r"defense-(1-ne|5-piercing|2-factory|3-west|4-south)", ["bin/defense", "{name}", "-q"], None),
]
# What regeneration can fix: something stands (or grew, or changed) where the plan wants to build.
HEALABLE = re.compile(r"cannot place .+ at |place: blocked at ")
BLOCKED = re.compile(r"blocked at (-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)")


def generator(name):
    """(command, pattern of the plans it rewrites) for a plan name, or None."""
    for pattern, command, group in GENERATORS:
        m = re.fullmatch(pattern, name)
        if m:
            first = m.group(1) if m.lastindex else ""
            return [c.format(name=name, group=first) for c in command], group or re.escape(name)
    return None


def healable(sig):
    return bool(HEALABLE.search(sig))


def littered(entities, x, y, standing=None):
    """For a spot the builders found blocked: (inserters to take away, spots to clear). The
    inserters are the plan's own that drop onto the entity planned at x,y, and onto the plan's
    other entities of that kind that do not stand (`standing`: a set of (x, y), or None)."""
    from . import build
    target = next((i for i, e in enumerate(entities) if e["x"] == x and e["y"] == y), None)
    if target is None:
        target = next((i for i, e in enumerate(entities) if "inserter" not in e["item"] and build.covers(e, (x, y))), None)
    if target is None or not build.feeders(entities, target):
        return [], []
    spots = [target]
    if standing is not None:
        spots += [i for i, e in enumerate(entities) if i != target and e["item"] == entities[target]["item"]
                  and (e["x"], e["y"]) not in standing and build.feeders(entities, i)]
    ins = []
    for i in spots:
        ins += [k for k in build.feeders(entities, i) if k not in ins]
    return [entities[k] for k in ins[:12]], [entities[i] for i in spots]


def on_failure(plan, sig, twice, state, log):
    """The foreman's hook (director.failure). A blocked spot that the plan's own inserters
    litter is cleared by a rescue worker at once; any other placing failure that repeats is
    regenerated; what neither fixes goes to the operator."""
    now = time.time()
    state.setdefault("why", {})[plan] = sig
    m = BLOCKED.search(sig)
    if m:
        x, y = float(m[1]), float(m[2])
        done = state.setdefault("unblocked", {})
        if now - done.get((plan, x, y), 0) > 600:
            entities = _json(PLANS / f"{plan}.json", {}).get("entities", [])
            inserters, spots = littered(entities, x, y, _standing(entities))
            if inserters:
                done[(plan, x, y)] = now
                state.setdefault("unblock", []).append({"plan": plan, "inserters": inserters, "spots": spots, "since": now})
                log(f"heal {plan}: {len(inserters)} inserters drop onto the empty spot at {x:g},{y:g}; a rescue worker takes them away")
                return
        elif not twice:
            return
    if not twice:
        return
    if not healable(sig):
        if state.setdefault("fail_count", {}).setdefault((plan, sig[:80]), 0) >= 1:
            attention.note("director", f"build:{plan}", f"{plan} keeps failing: {sig[:160]}",
                           f"bin/build check plans/{plan}.json --partial")
        state["fail_count"][(plan, sig[:80])] += 1
        return
    gen = generator(plan)
    if not gen:
        attention.note("director", f"build:{plan}", f"{plan} cannot be placed ({sig[:140]}) and has no generator in "
                       "agent/autopilot.py GENERATORS: regenerate or edit the plan by hand",
                       f"bin/build check plans/{plan}.json --partial")
        return
    if now - state.setdefault("healed", {}).get(plan, 0) < HEAL_AGAIN:
        attention.note("director", f"build:{plan}", f"{plan} still cannot be placed after it was regenerated ({sig[:140]})",
                       f"bin/build check plans/{plan}.json --partial   # then: {' '.join(gen[0])}")
        return
    if not state.get("heal") and not state.get("heal_wanted"):
        state["heal_wanted"] = {"plan": plan, "sig": sig}


def _standing(entities):
    """Positions of our entities around the plan, from runtime/world.db (None when unreadable)."""
    try:
        import sqlite3
        xs, ys = [e["x"] for e in entities], [e["y"] for e in entities]
        db = sqlite3.connect(f"file:{RUNTIME / 'world.db'}?mode=ro", uri=True, timeout=5)
        rows = db.execute("select x, y from entity where force = 'player' and x between ? and ? and y between ? and ?",
                          (min(xs) - 1, max(xs) + 1, min(ys) - 1, max(ys) + 1)).fetchall()
        db.close()
        return set(rows)
    except Exception:
        return None


def unblock(status, state, log, leaving):
    """Send a free rescue worker to take away the littering inserters; the foreman's next
    round places the entity first and the inserters after it (build.feeders_after)."""
    tasks = state.get("unblock") or []
    sentinel = state.get("sentinel")
    if not tasks or sentinel is None:
        return
    now = time.time()
    task = tasks[0]
    if now - task["since"] > 600:
        tasks.pop(0)
        return
    free = sentinel.free(status, leaving)
    if not free:
        return
    tasks.pop(0)
    cmds = []
    for e in task["inserters"]:
        cmds += [{"type": "walk", "x": e["x"], "y": e["y"], "radius": 4},
                 {"type": "unbuild", "x": e["x"], "y": e["y"], "name": e["item"]}]
    for e in task["spots"]:
        cmds += [{"type": "walk", "x": e["x"], "y": e["y"], "radius": 4},
                 {"type": "pickup", "x": e["x"], "y": e["y"], "radius": 2.5}]
    sentinel.send(free[0], cmds, "unblock", status, leaving)
    plan = task["plan"]
    state.setdefault("fails", {}).pop(plan, None)
    state.setdefault("stands", {}).pop(plan, None)
    state.setdefault("skip", {})[plan] = now + 60   # the worker needs a moment to get there
    log(f"heal {plan}: {free[0]} unbuilds {len(task['inserters'])} inserters and clears {len(task['spots'])} spots; the plan is retried in a minute")


def heal(state, log):
    """Regenerate a plan that cannot be placed: fresh scan, back up, run the generator (a
    child process, polled), check the result with the game; restore the old files when the
    result is no better."""
    from . import build, world
    now = time.time()
    h = state.get("heal")
    if not h:
        want = state.pop("heal_wanted", None)
        if not want:
            return
        plan = want["plan"]
        command, group = generator(plan)
        world.scan(full=False)
        HEAL_DIR.mkdir(parents=True, exist_ok=True)
        backup = {}
        for path in PLANS.glob("*.json"):
            if re.fullmatch(group, path.stem):
                backup[path.name] = path.read_text(encoding="utf-8")
                (HEAL_DIR / f"{path.stem}.{int(now)}.json").write_text(backup[path.name], encoding="utf-8")
        with open(HEAL_LOG, "a", encoding="utf-8") as out:
            out.write(f"\n=== {time.strftime('%H:%M:%S')} {plan}: {want['sig']}\n$ {' '.join(command)}\n")
            out.flush()
            proc = subprocess.Popen(command, cwd=ROOT, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        state["heal"] = {"plan": plan, "sig": want["sig"], "proc": proc, "since": now, "backup": backup, "command": command}
        state.setdefault("healed", {})[plan] = now
        log(f"heal {plan}: regenerating with `{' '.join(command)}` after a fresh scan ({want['sig'][:120]})")
        return
    proc, plan = h["proc"], h["plan"]
    code = proc.poll()
    if code is None:
        if now - h["since"] < HEAL_TIMEOUT:
            return
        proc.kill()
        code = "timeout"
    state["heal"] = None
    try:   # a generator that writes a whole family (bin/blue all) must not bring retired plans back
        from . import retire
        retire.check(fix=True)
    except Exception as error:
        log(f"heal {plan}: retire check failed: {error}")
    problem = None
    if code != 0:
        problem = f"the generator ended with {code} (runtime/logs/heal.log)"
    else:
        try:
            old = json.loads(h["backup"].get(f"{plan}.json", '{"entities": []}'))["entities"]
            new = json.loads((PLANS / f"{plan}.json").read_text(encoding="utf-8"))["entities"]
            was = {(e["item"], e["x"], e["y"]) for e in old}
            kept = len(was & {(e["item"], e["x"], e["y"]) for e in new}) / max(1, len(was))
            if kept < 0.7:
                problem = f"the new plan keeps only {kept:.0%} of the old one's entities"
            else:
                build.prepare(PLANS / f"{plan}.json", workers=1, partial=True)
        except (SystemExit, OSError, ValueError, KeyError, RuntimeError) as error:
            problem = " ".join(str(error).split())[:200]
    command = " ".join(h["command"])
    if problem:
        for name, text in h["backup"].items():
            write_atomic(PLANS / name, text)
        log(f"heal {plan}: regeneration did not help ({problem}); the old plan files are back")
        attention.note("director", f"build:{plan}", f"{plan} cannot be placed ({h['sig'][:120]}); regenerating did not help: {problem}",
                       f"bin/build check plans/{plan}.json --partial   # generator: {command}")
        return
    attention.clear("director", f"build:{plan}")
    for key in ("fails", "skip", "stands"):
        state.setdefault(key, {}).pop(plan, None)
    state["next"] = 0
    log(f"heal {plan}: regenerated and placeable again; old files in runtime/heal/")


# --- the assault campaign as a child ---------------------------------------------------------

def assault_pids():
    """Pids of running `bin/assault campaign|run` processes (ours or started by hand)."""
    try:
        out = subprocess.run(["pgrep", "-f", r"^\S*python\S* \S*bin/assault (campaign|run)"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [int(p) for p in out.split() if p.isdigit() and int(p) != os.getpid()]


def nests_in_reach(now=None):
    """Nests the campaign would take: the cloud reaches them or is ASSAULT_REACH chunks away.
    From runtime/threat-nests.json (agent/threat.py writes it every minute); [] when stale."""
    now = now or time.time()
    try:
        if now - NESTS.stat().st_mtime > 600:
            return []
    except OSError:
        return []
    return [n for n in _json(NESTS, []) if n.get("cloud_gap", 99) <= ASSAULT_REACH or (n.get("pollution") or 0) > 0]


def assault(state, log, start=None):
    """One campaign at a time. Start when the budget allows an assault and a nest is in reach;
    adopt a campaign somebody started by hand; stop a campaign that only waits for the depot
    while repairs need the iron. `start`: for tests, replaces the process launch."""
    from . import schedule
    now = time.time()
    a = state.get("assault")
    if a is None:   # the rest after the last campaign outlives a restart of the director
        a = state["assault"] = {k: v for k, v in _json(ASSAULT_STATE, {}).items() if k in ("not_before", "ended", "cleared")}
    if now < a.get("check", 0):
        return
    a["check"] = now + 30
    # `bin/assault stop` sets "stop" in runtime/assault.json: no new campaign until the operator
    # starts one by hand (2026-12-20: defence by equipment, not by crowds of armed workers).
    if start is None and _json(RUNTIME / "assault.json", {}).get("stop") and not assault_pids():
        a["state"] = "stopped by the operator (bin/assault run starts it again)"
        return
    proc = a.get("proc")
    if proc is not None and proc.poll() is not None:
        a["proc"] = proc = None
    pids = assault_pids() if start is None else ([a["pid"]] if proc else [])
    go, _, why = schedule.allowance("assault")
    budget = _json(schedule.BUDGET, {})
    if pids:
        if not a.get("running"):
            a.update(running=True, pid=pids[0], since=now, offset=_size(ASSAULT_LOG), adopted=proc is None)
            if proc is None:
                log(f"assault: a campaign is running already (pid {pids[0]}); the director watches it")
        waiting = "waiting for the depot" in _tail(ASSAULT_LOG)
        if budget.get("mode") == "repair" and waiting:
            since = a.setdefault("repair_since", now)
            if now - since > 300:
                for pid in pids:
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except OSError:
                        pass
                subprocess.Popen([str(ROOT / "bin" / "assault"), "abort"], cwd=ROOT, stdin=subprocess.DEVNULL,
                                 stdout=open(ASSAULT_OUT, "a"), stderr=subprocess.STDOUT, start_new_session=True)
                a.update(stopped=now, not_before=now + ASSAULT_REST)
                log("assault: campaign stopped while it waited for the depot (repairs need the iron)")
        else:
            a.pop("repair_since", None)
        a["state"] = "running" + (" (waiting for the depot)" if waiting else "")
        return
    if a.get("running"):
        a["running"] = False
        text = _read_from(ASSAULT_LOG, a.get("offset", 0))
        cleared = text.count("IS DEAD")
        left = re.findall(r"left alone after two failures: (\[[^\]]+\])", text)
        a.update(ended=now, cleared=cleared, not_before=now + (ASSAULT_REST if cleared else ASSAULT_REST_BAD))
        write_atomic(ASSAULT_STATE, json.dumps({k: a.get(k) for k in ("not_before", "ended", "cleared")}) + "\n")
        log(f"assault: campaign ended, {cleared} nests cleared" + (f", left alone: {left[-1]}" if left else ""))
        if left or (not cleared and not a.get("adopted") and not a.get("stopped", 0) > a.get("since", 0)):
            attention.note("director", "assault", f"the assault campaign ended with {cleared} nests cleared"
                           + (f" and left {left[-1]} alone after two failures" if left else "")
                           + "; the director tries again in an hour", "tail -40 runtime/logs/assault.log; bin/assault next")
        else:
            attention.clear("director", "assault")
    targets = nests_in_reach(now)
    if not targets:
        a["state"] = "idle: no nest within 2 chunks of the pollution cloud"
        return
    if now < a.get("not_before", 0):
        a["state"] = f"resting {int((a['not_before'] - now) / 60)} min after the last campaign; {len(targets)} nests in reach"
        return
    if not go:
        a["state"] = f"waiting: {why}"
        return
    if start is not None:
        a["proc"], a["pid"] = start(), 0
    else:
        out = open(ASSAULT_OUT, "a")
        a["proc"] = subprocess.Popen([str(ROOT / "bin" / "assault"), "campaign"], cwd=ROOT, stdin=subprocess.DEVNULL,
                                     stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        a["pid"] = a["proc"].pid
    a.update(running=True, since=now, offset=_size(ASSAULT_LOG), adopted=False, state="running")
    log(f"assault: campaign started (pid {a['pid']}): {len(targets)} nests in reach of the cloud; {why}")


def _size(path):
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _read_from(path, offset):
    try:
        with open(path, "rb") as f:
            f.seek(min(offset, _size(path)))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _tail(path, size=400):
    text = _read_from(path, max(0, _size(path) - size)).strip().splitlines()
    return text[-1] if text else ""


# --- milestones ------------------------------------------------------------------------------

def _milestones():
    return _json(MILESTONES, {"done": {}, "launches": []})


def _reach(m, key, note, log):
    if key not in m["done"]:
        m["done"][key] = {"time": int(time.time()), "note": note}
        write_atomic(MILESTONES, json.dumps(m, ensure_ascii=False, indent=1) + "\n")
        log(f"milestone: {key} ({note})")


def triggers(state, log, world, plans):
    """Trigger technologies: when the plan that sets one off works (oil-east's first pumpjack
    runs -> oil-processing), check the technology came. Runs with every scheduler pass."""
    now = time.time()
    m = _milestones()
    for p in plans.values():
        tech = p.gives.get("trigger")
        if not tech or tech not in world.tech:
            continue
        key = f"trigger:{tech}"
        if world.tech[tech]["done"]:
            _reach(m, key, f"set off by {p.name}", log)
            attention.clear("director", key)
            continue
        pumps = [e for e in p.ents if e["item"] == "pumpjack"]
        if pumps:
            works = any(world.status.get((round(e["x"] * 2), round(e["y"] * 2)), ("", ""))[1] == "working" for e in pumps)
        else:
            works = not p.missing
        since = state.setdefault("trigger_since", {})
        if not works:
            since.pop(tech, None)
        elif now - since.setdefault(tech, now) > 300:
            attention.note("director", key, f"{p.name} works but the trigger technology {tech} has not come "
                           f"(trigger: {world.tech[tech]['trigger']})", "bin/techplan; bin/doctor")


SILO_LUA = """local e = game.surfaces[1].find_entity("rocket-silo", {%s, %s}) local f = game.forces.player
local o = {launched = f.rockets_launched, tick = game.tick}
if e then
  o.parts = e.rocket_parts
  for k, v in pairs(defines.rocket_silo_status) do if v == e.rocket_silo_status then o.status = k end end
  local ok, inv = pcall(function() return e.get_inventory(defines.inventory.rocket_silo_rocket) end)
  if ok and inv then o.satellite = inv.get_item_count("satellite") end
  if %s and o.status == "rocket_ready" and (o.launched == 0 or (o.satellite or 0) > 0) then
    local fired, r = pcall(function() return e.launch_rocket() end)
    o.fired = fired and tostring(r) or ("error: " .. tostring(r))
  end
end
rcon.print(helpers.table_to_json(o))"""
LAUNCH_BY_HAND = ("bin/rcon -l 'local e = game.surfaces[1].find_entities_filtered{name=\"rocket-silo\", force=\"player\", "
                  "position={%s, %s}, radius=3}[1] rcon.print(e and e.launch_rocket())'")


def rocket(state, log, lua=None):
    """Once the silo stands (state["silo"], from world.db): every 30 s one small call at the
    silo. The first rocket is launched the moment it is ready; later ones when a satellite is
    in it. Launches are recorded in runtime/milestones.json.
    UNVERIFIED until the first silo stands (the status names and inventory were read from the
    game on 2026-12-19; launch_rocket() has not run yet): the operator is told to watch."""
    silo = state.get("silo")
    now = time.time()
    # `bin/rocket hold` (runtime/rocket-hold) keeps this launcher's hands off; agent/rocket.py
    # tick (director.endgame) loads the satellites.
    if not silo or now < state.get("rocket_next", 0):
        return
    state["rocket_next"] = now + 30
    if lua is None:
        from . import rcon
        lua = rcon.lua
    o = json.loads(lua(SILO_LUA % (silo[0], silo[1], "false" if (RUNTIME / "rocket-hold").exists() else "true"), timeout=10) or "{}")
    state["rocket"] = o
    m = _milestones()
    by_hand = LAUNCH_BY_HAND % silo
    _reach(m, "silo", f"the rocket silo stands at {silo[0]:g},{silo[1]:g}", log)
    if not m["launches"] and o.get("launched", 0) == 0:
        attention.note("director", "launch-unverified", "the silo stands: the automatic launch has never run. When bin/status "
                       "shows `rocket_ready` for 2 minutes without a launch, launch by hand", by_hand, level="info")
    if o.get("fired"):
        log(f"milestone: launch ordered (parts {o.get('parts')}, satellite {o.get('satellite')}): {o['fired']}")
    if o.get("launched", 0) > len(m["launches"]):
        while len(m["launches"]) < o["launched"]:
            m["launches"].append({"time": int(now), "tick": o.get("tick"), "number": len(m["launches"]) + 1})
        write_atomic(MILESTONES, json.dumps(m, ensure_ascii=False, indent=1) + "\n")
        log(f"milestone: rocket {o['launched']} launched")
        attention.clear("director", "launch-unverified")
        attention.clear("director", "launch")
    ready = o.get("status") == "rocket_ready"
    since = state.setdefault("ready_since", now) if ready else state.pop("ready_since", None)
    if ready and now - since > 120:
        if o.get("launched", 0) and not o.get("satellite"):
            # TODO: carry a satellite to the silo with a worker when no inserter loads it
            # (crew `put` into the silo's rocket inventory is untested).
            attention.note("director", "launch", "a rocket has been ready for 2 minutes without a satellite in it: put one in "
                           "(the rocket-satellite plan's inserter should), or launch it empty", by_hand)
        else:
            attention.note("director", "launch", f"the rocket is ready but did not launch ({o.get('fired')})", by_hand)
    elif not ready:
        attention.clear("director", "launch")


# --- state for bin/status and the heartbeat ---------------------------------------------------

def dump(state, status):
    now = time.time()
    try:
        HEARTBEAT.write_text(str(int(now)))
    except OSError:
        pass
    if now < state.get("dump", 0):
        return
    state["dump"] = now + 15
    out = Counter_(v["plan"] for v in (state.get("out") or {}).values() if not v.get("failed"))
    h, a = state.get("heal"), state.get("assault") or {}
    data = {
        "time": int(now), "pid": os.getpid(),
        "schedule": state.get("sched"),
        "building": out,
        "workers": len(status or {}),
        "skip": {p: int(t - now) for p, t in (state.get("skip") or {}).items() if t > now},
        "fails": {p: f["sig"][:160] for p, f in (state.get("fails") or {}).items()},
        "starved": sorted(state.get("starved") or {}),
        "why": {p: w[:160] for p, w in (state.get("why") or {}).items()},
        "unblock": [t["plan"] for t in state.get("unblock") or []],
        "heal": {"plan": h["plan"], "since": int(h["since"]), "command": " ".join(h["command"])} if h else None,
        "healed": {p: int(t) for p, t in (state.get("healed") or {}).items()},
        "assault": {k: a.get(k) for k in ("state", "running", "pid", "since", "ended", "cleared", "adopted")},
        "research_queue": state.get("research_queue"),
        "defence_notes": state.get("defence_last") or [],
        "perimeter": state.get("perimeter_out"),
        "rocket": state.get("rocket"),
        "silo": state.get("silo"),
    }
    write_atomic(STATE, json.dumps(data, ensure_ascii=False, indent=1) + "\n")


def Counter_(names):
    out = {}
    for n in names:
        out[n] = out.get(n, 0) + 1
    return out


def tick(status, state, log, leaving=None):
    """Once a director pass. Returns nothing; every part is guarded."""
    for name, fn in (("schedule", lambda: schedule_pass(state, log)),
                     ("unblock", lambda: unblock(status, state, log, leaving if leaving is not None else set())),
                     ("heal", lambda: heal(state, log)),
                     ("assault", lambda: assault(state, log)),
                     ("rocket", lambda: rocket(state, log)),
                     ("state", lambda: dump(state, status))):
        if name == "unblock" and status is None:
            continue
        try:
            fn()
        except (Exception, SystemExit) as error:
            key = ("autopilot_error", name)
            if time.time() - state.get(key, 0) > 300:   # the same trouble is not logged every second
                state[key] = time.time()
                log(f"error in autopilot {name}: {error!r}"[:400])
