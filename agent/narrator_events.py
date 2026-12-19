"""Event detection for the narrator: snapshots in, events out. Pure functions, no I/O.

A snapshot is the dict agent/narrator.py builds from lua/observe/narrator.lua:
  played      ticks played
  research    {"name", "progress"} or None;  queue [names];  researched [names]
  unlocks     {tech: [recipe names]} for the current and queued technologies
  made        {item: total ever made};  flow {item: per minute};  fluids {fluid: total}
  power       {"used", "made", "cap"} in kW
  kills       {entity: count} killed by us;  losses {entity: count} of ours lost
  status      {entity name: {status: count}}
  plans       [{"name", "done", "total"}] in build-queue order
  round_age   seconds since the foreman last sent builders out (None: unknown)
  active      the plan those builders went to
  calm        seconds since the kill and loss counters last moved
"""
import copy
import re
from dataclasses import dataclass, field

PACKS = ["automation-science-pack", "logistic-science-pack", "military-science-pack",
         "chemical-science-pack", "production-science-pack", "utility-science-pack"]
ENEMY = ("biter", "spitter", "worm", "spawner")
CALM = 20  # seconds without a kill or a loss before a fight is summed up
BASE, NEAR = (0.0, -40.0), 230  # the middle of the base, and how far from it a sighting is "at the base"

# Priorities: lower is said first.
URGENT, MILESTONE, WORK, MINOR, STATUS = 0, 1, 2, 3, 4


@dataclass
class Event:
    kind: str
    key: str            # the fact itself: a key is spoken once (status facts: see sig)
    prio: int
    data: dict = field(default_factory=dict)
    ttl: float = 300    # seconds it stays worth saying
    sig: object = None  # status facts are repeated only after this changed
    once: bool = True   # False: the same key may come again with new numbers (records)


def spm(snapshot):
    """Science packs made per minute, all colours together."""
    flow = snapshot.get("flow") or {}
    return sum(flow.get(p, 0) for p in PACKS)


def _enemy_kills(snapshot):
    return sum(n for name, n in (snapshot.get("kills") or {}).items() if any(e in name for e in ENEMY))


def _lost(snapshot):
    losses = snapshot.get("losses") or {}
    workers = losses.get("character", 0)
    return sum(losses.values()) - workers, workers


def _status(snapshot, status, prefix=""):
    return sum(counts.get(status, 0) for name, counts in (snapshot.get("status") or {}).items()
               if name.startswith(prefix))


def _total(snapshot, prefix):
    return sum(sum(counts.values()) for name, counts in (snapshot.get("status") or {}).items()
               if name.startswith(prefix))


def building(snapshot):
    """The plan under construction: the one the foreman last sent builders to, else the first
    in the queue that does not stand yet, or None."""
    unfinished = [p for p in snapshot.get("plans") or [] if p["done"] < p["total"]]
    age = snapshot.get("round_age")
    if age is not None and age < 240:
        for plan in unfinished:
            if plan["name"] == snapshot.get("active"):
                return plan
    return unfinished[0] if unfinished else None


LOG_ROUND = re.compile(r"^(\d\d:\d\d:\d\d) build (\S+): (\d+) builders placing (\d+), (\d+) left for later$")
LOG_NEAR = re.compile(r"^(\d\d:\d\d:\d\d) enemies near: (.*)$")
LOG_RESULT = re.compile(r"^(\d\d:\d\d:\d\d) result: (nest cleared|withdrawn)")   # runtime/logs/assault.log
LOG_KILLS = re.compile(r"^(\d\d:\d\d:\d\d) kills: (.*)$")


def parse_log(lines):
    """director.log and assault.log lines -> [{"type": "round", ...} | {"type": "near", "count": n}
    | {"type": "assault", "result": "cleared"/"withdrawn", "spawners": n}]."""
    out = []
    for line in lines:
        m = LOG_RESULT.match(line.strip())
        if m:
            out.append({"type": "assault", "at": m[1], "result": "cleared" if m[2] == "nest cleared" else "withdrawn",
                        "spawners": 0})
            continue
        m = LOG_KILLS.match(line.strip())
        if m and out and out[-1]["type"] == "assault":
            out[-1]["spawners"] = sum(int(n) for n in re.findall(r"spawner'?: (\d+)", m[2]))
            continue
        m = LOG_ROUND.match(line.strip())
        if m:
            out.append({"type": "round", "at": m[1], "plan": m[2], "builders": int(m[3]),
                        "placing": int(m[4]), "left": int(m[5])})
            continue
        m = LOG_NEAR.match(line.strip())
        if m:
            # Only sightings at the base: the assault team's fights far away are not "near".
            count = sum(int(n) for n, x, y in re.findall(r"(\d+) at (-?[\d.]+),(-?[\d.]+)", m[2])
                        if (float(x) - BASE[0]) ** 2 + (float(y) - BASE[1]) ** 2 < NEAR ** 2)
            if count:
                out.append({"type": "near", "at": m[1], "count": count})
    return out


def waiting(cur):
    """What the factory is waiting for right now, most important first."""
    events = []

    def add(cause, sig, **data):
        events.append(Event("waiting", f"wait:{cause}", STATUS, dict(data, cause=cause), ttl=120, sig=sig))

    power = cur.get("power") or {}
    cap, used = power.get("cap") or 0, power.get("used") or 0
    if cap and used >= 0.92 * cap:
        add("low_power", round(used / 500), used=used, cap=cap)
    labs = _total(cur, "lab")
    starved = _status(cur, "missing_science_packs", "lab")
    if starved and not _status(cur, "working", "lab"):
        add("labs_starved", starved, labs=starved)
    plan = building(cur)
    age = cur.get("round_age")
    if plan and age is not None and age >= 120:
        left = plan["total"] - plan["done"]
        add("build_waiting", left // 25, plan=plan["name"], left=left, done=plan["done"], total=plan["total"])
    if labs and not cur.get("research") and not cur.get("queue"):
        add("research_idle", 0)
    dark = _status(cur, "no_power")
    if dark >= 3:  # one pole short somewhere is not worth a line
        add("no_power", dark, machines=dark)
    assemblers = _total(cur, "assembling-machine")
    short = _status(cur, "item_ingredient_shortage", "assembling-machine")
    if assemblers >= 4 and short >= 0.6 * assemblers:
        add("shortage", short // 3, short=short, total=assemblers)
    drills = _total(cur, "electric-mining-drill")
    blocked = _status(cur, "waiting_for_space_in_destination", "electric-mining-drill")
    if drills >= 4 and blocked >= 0.5 * drills:
        add("drills_blocked", blocked // 4, blocked=blocked, total=drills)
    return events


def _plan_states(cur, mem):
    """Finished, extended and rebuilt plans. A plan counts as standing only when two separate
    counts in a row found every piece (a round that is merely sent out proves nothing). Per plan
    `mem["plans"]` keeps: ann (the size announced as standing), full (the last count was full),
    settled (standing confirmed), dipped (pieces went missing after it stood), lost (our losses
    when it last stood). The first sight of a plan that already stands is not news."""
    events = []
    states = mem.setdefault("plans", {})
    lost_now = _lost(cur)[0]
    for plan in cur.get("plans") or []:
        name, done, total = plan["name"], plan["done"], plan["total"]
        if not total:
            continue
        st = states.get(name)
        if st is None:
            full = done >= total
            states[name] = {"ann": total if full else None, "full": full, "settled": full, "dipped": False,
                            "at": plan.get("at"), "n": 0, "lost": lost_now}
            continue
        if plan.get("at") is not None and plan.get("at") == st.get("at"):
            continue  # the same count as last time: not a second look
        st["at"] = plan.get("at")
        if done >= total:
            if st["full"] and not st["settled"]:
                st["settled"] = True
                data = {"plan": name, "total": total}
                if st["ann"] is None:
                    events.append(Event("plan_done", f"plan_done:{name}", MILESTONE, data, ttl=900))
                elif total > st["ann"]:
                    st["n"] += 1
                    events.append(Event("plan_extended", f"plan_extended:{name}:{total}", WORK,
                                        dict(data, added=total - st["ann"]), ttl=600))
                elif st["dipped"]:
                    st["n"] += 1
                    events.append(Event("plan_repaired", f"plan_repaired:{name}:{st['n']}", WORK,
                                        dict(data, biters=lost_now > st.get("lost", lost_now)), ttl=600))
                st["ann"], st["dipped"], st["lost"] = total, False, lost_now
            st["full"] = True
        else:
            if st["settled"] and total == st["ann"]:
                st["dipped"] = True  # it stood, and now pieces are missing: damage, or taken down
            st["full"] = st["settled"] = False
    return events


def detect(prev, cur, mem, log=(), notable=()):
    """Events between two snapshots. `mem` holds the baselines that outlive a snapshot pair
    (records, kill counts); a new copy is returned. `log` is parse_log() output for the lines
    written since the last call; `notable` the items whose first production is worth a line.
    With no previous snapshot only the baselines are set: nothing is news yet."""
    mem = copy.deepcopy(mem) if mem else {}
    events = []
    kills, (lost, workers) = _enemy_kills(cur), _lost(cur)
    rate = spm(cur)
    hours = int((cur.get("played") or 0) // 216000)
    start = prev or cur  # baselines begin at the older snapshot
    mem.setdefault("kills", _enemy_kills(start))
    mem.setdefault("lost", _lost(start)[0])
    mem.setdefault("workers", _lost(start)[1])
    mem.setdefault("spm", spm(start))
    mem.setdefault("hours", int((start.get("played") or 0) // 216000))
    for key, value in (("kills", kills), ("lost", lost), ("workers", workers)):
        mem[key] = min(mem[key], value)  # another save: start counting again

    for entry in log:
        if entry["type"] == "near":
            events.append(Event("enemies_near", f"near:{entry['at'][:4]}", URGENT, {"count": entry["count"]}, ttl=60))
        elif entry["type"] == "round":
            plan = next((p for p in cur.get("plans") or [] if p["name"] == entry["plan"]), None)
            data = dict(entry, done=plan and plan["done"], total=plan and plan["total"])
            events.append(Event("build_round", f"round:{entry['plan']}:{entry['at']}", WORK, data, ttl=75))
        elif entry["type"] == "assault":
            events.append(Event("assault", f"assault:{entry['at']}", MILESTONE, dict(entry), ttl=600))
    # Several sightings in one batch are one fact.
    seen = set()
    events = [e for e in events if not (e.key in seen or seen.add(e.key))]

    if prev is None:
        return events, mem

    # Research.
    finished = [t for t in cur.get("researched") or [] if t not in set(prev.get("researched") or [])]
    now_on = (cur.get("research") or {}).get("name")
    for tech in finished:
        unlocked = (cur.get("unlocks") or {}).get(tech) or (prev.get("unlocks") or {}).get(tech) or []
        events.append(Event("research_done", f"research_done:{tech}", MILESTONE,
                            {"tech": tech, "unlocks": unlocked, "next": now_on,
                             "count": len(cur.get("researched") or [])}, ttl=600))
    was_on = (prev.get("research") or {}).get("name")
    if now_on and now_on != was_on and not finished:
        events.append(Event("research_started", f"research_started:{now_on}", MINOR,
                            {"tech": now_on, "unlocks": (cur.get("unlocks") or {}).get(now_on) or []}, ttl=180))

    # Plans.
    events += _plan_states(cur, mem)
    before = {p["name"]: p for p in prev.get("plans") or []}
    for plan in cur.get("plans") or []:
        old = before.get(plan["name"])
        if not old or not plan["total"] or old["total"] != plan["total"]:
            continue  # new or regenerated: nothing to compare with
        name, done, total = plan["name"], plan["done"], plan["total"]
        if done < total and not (mem.get("plans") or {}).get(name, {}).get("dipped"):
            quarter = 4 * done // total
            if quarter > 4 * old["done"] // total and quarter in (1, 2, 3):
                events.append(Event("plan_progress", f"plan_progress:{name}:{total}:{quarter}", MINOR,
                                    {"plan": name, "done": done, "total": total, "left": total - done,
                                     "percent": 100 * done // total}, ttl=240))

    # Production.
    if rate >= 5 and rate >= 1.25 * mem["spm"] and rate - mem["spm"] >= 5:
        events.append(Event("spm_record", "spm_record", WORK, {"spm": rate, "before": mem["spm"]}, ttl=300, once=False))
        mem["spm"] = rate
    made_before = dict(prev.get("made") or {}, **(prev.get("fluids") or {}))
    for item, count in dict(cur.get("made") or {}, **(cur.get("fluids") or {})).items():
        if item in notable and count > 0 and not made_before.get(item):
            events.append(Event("first_product", f"first:{item}", WORK, {"item": item}, ttl=600))

    # Fights: summed up once the counters have stood still for a while.
    quiet = (cur.get("calm") or 0) >= CALM
    fought = (kills - mem["kills"], lost - mem["lost"], workers - mem["workers"])
    if any(n > 0 for n in fought) and quiet:
        events.append(Event("attack", f"attack:{kills}:{lost}:{workers}", MILESTONE,
                            {"kills": max(0, fought[0]), "buildings": max(0, fought[1]),
                             "workers": max(0, fought[2])}, ttl=300))
        mem.update(kills=kills, lost=lost, workers=workers)

    # Power: the whole plant down, and back.
    power = cur.get("power") or {}
    dark = (power.get("cap") or 0) > 0 and (power.get("used") or 0) < 50 and _status(cur, "no_power") >= 10
    mem.setdefault("dark", dark)
    if dark and not mem["dark"]:
        events.append(Event("power_out", f"power_out:{cur.get('played')}", URGENT,
                            {"machines": _status(cur, "no_power")}, ttl=120))
    elif mem["dark"] and not dark and (power.get("used") or 0) >= 300:
        events.append(Event("power_back", f"power_back:{cur.get('played')}", MILESTONE,
                            {"mw": power["used"] / 1000}, ttl=300))
    if dark or (power.get("used") or 0) >= 300:
        mem["dark"] = dark

    # Radars and rockets.
    radars = cur.get("radars")
    if radars is not None:
        mem.setdefault("radars", radars)
        if radars > mem["radars"]:
            events.append(Event("radar_built", "radar_built", MINOR, {"radars": radars, "new": radars - mem["radars"]},
                                ttl=300, once=False))
            mem["radars"] = radars  # the most ever seen: a rebuilt radar is not news
    rockets = cur.get("rockets") or 0
    mem.setdefault("rockets", rockets)
    if rockets > mem["rockets"]:
        events.append(Event("rocket_launched", f"rocket:{rockets}", URGENT, {"rockets": rockets}, ttl=900))
        mem["rockets"] = rockets

    if hours > mem["hours"]:
        mem["hours"] = hours
        events.append(Event("hour", f"hour:{hours}", MINOR,
                            {"hours": hours, "researched": len(cur.get("researched") or [])}, ttl=600))

    return events + waiting(cur), mem
