"""One screen for the operator: where the run stands and what only the operator can fix.

  bin/status           plain text, under 60 lines; read it every 10-15 minutes
  bin/status --json    the same facts as JSON

Cheap: reads runtime/world.db, runtime/*.json and the logs. No RCON, nothing is changed.
Lines that start with `!` need a look; the ATTENTION list gives the command to run for each.
"""
import json
import re
import subprocess
import sys
import time

from . import attention, schedule
from .paths import ROOT, RUNTIME

LOGS = RUNTIME / "logs"
TICKS_PER_HOUR = 216000
STAGES = [("oil-processing", "oil: build oil-east so that its pumpjacks set off oil-processing"),
          ("chemical-science-pack", "research towards blue science"),
          ("production-science-pack", "blue science; research towards purple and yellow"),
          ("utility-science-pack", "purple science; research towards yellow"),
          ("rocket-silo", "all packs; research towards the rocket silo")]
SERVICES = {"director": r"bin/director", "narrator": r"agent\.narrator import main",
            "chatter": r"agent\.chatter import main", "client": r"x64/factorio --mp-connect",
            "watchdog": r"agent\.watchdog import main"}


def _json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _age(path):
    try:
        return time.time() - path.stat().st_mtime
    except OSError:
        return None


def _clock_age(stamp):
    """Seconds since an HH:MM:SS of today (or yesterday)."""
    now = time.localtime()
    h, m, s = (int(v) for v in stamp.split(":"))
    return ((now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec) - (h * 3600 + m * 60 + s)) % 86400


def _tail(path, lines=400):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - lines * 160))
            return f.read().decode("utf-8", "replace").splitlines()[-lines:]
    except OSError:
        return []


def _last_line(path):
    for line in reversed(_tail(path, 20)):
        m = re.match(r"(\d\d:\d\d:\d\d) (.*)", line)
        if m:
            return _clock_age(m[1]), m[2]
    return None, ""


def _alive(pattern):
    try:
        return bool(subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True, timeout=5).stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return None


def _dur(seconds):
    if seconds is None:
        return "?"
    seconds = int(seconds)
    return f"{seconds} s" if seconds < 120 else f"{seconds // 60} min" if seconds < 7200 else f"{seconds / 3600:.1f} h"


def gather():
    now = time.time()
    world, graph, plans = schedule.load()
    try:
        inc = schedule.income(world, graph, plans)
        order, reasons, later = schedule.propose(world, graph, plans, inc)
        auto = _json(RUNTIME / "autopilot.json", {})
        miles = _json(RUNTIME / "milestones.json", {"done": {}, "launches": []})
        budget = _json(RUNTIME / "budget.json", {})
        queue = [n for n in _json(ROOT / "config" / "build-queue.json", []) if n in plans]
        d = {"time": int(now), "tick": world.tick, "db_age": int(now) - world.synced}

        # stage
        launches = len(miles.get("launches") or [])
        stage = next((f"{i + 1}/7 {text}" for i, (tech, text) in enumerate(STAGES)
                      if tech in world.tech and not world.tech[tech]["done"]), None)
        if stage is None:
            silo = any(n == "rocket-silo" for n in world.ent.values())
            stage = ("6/7 build the silo and the rocket parts, launch" if not launches and not silo else
                     "6/7 the silo stands: first launch" if not launches else f"7/7 {launches} rockets launched: satellites, then the megabase")
        d["stage"] = stage
        d["roadmap"] = (ROOT / "docs" / "roadmap.md").exists()

        # research
        row = world.db.execute("select value from meta where key = 'research'").fetchone()
        name = row[0] if row else None
        pts = world.db.execute("select time, value from sample where key = 'research:progress' and time > ? order by time",
                               (world.latest - 300,)).fetchall()
        eta = None
        if len(pts) >= 2 and pts[-1][1] > pts[0][1] and pts[-1][0] > pts[0][0]:
            eta = (1 - pts[-1][1]) / ((pts[-1][1] - pts[0][1]) / (pts[-1][0] - pts[0][0]))
        goal = [t for t in schedule.needed_techs(world, graph["goal"]) if not world.tech[t]["done"]]
        d["research"] = {"now": name, "progress": pts[-1][1] if pts else None, "eta_s": eta,
                         "next": [q for q in (auto.get("research_queue") or []) if q != name][:4],
                         "to_goal": len(goal)}
        d["science"] = {"per_min": round(inc["science"], 1), "target": inc["science_target"],
                        "packs": {schedule.PACK_LEVEL[i].split("-")[0]: round(inc["packs_used"][schedule.PACK_LEVEL[i]], 1) for i in range(5)},
                        "labs": inc["labs"]}
        d["income"] = {i: round(inc["measured"].get(i, 0)) for i in ("iron-plate", "copper-plate", "steel-plate", "stone-brick")}
        d["depot"] = {i: world.depot[i] for i in ("iron-plate", "copper-plate", "steel-plate", "stone-brick")}
        d["power"] = {"used_mw": round(inc["power_kw"] / 1000, 1), "capacity_mw": round(inc["capacity_kw"] / 1000, 1)}
        try:   # agent/powercrit.py: the brownout alarm and the power-critical repairs
            from . import powercrit
            pc = powercrit.read()
            d["power"]["alarm"] = (pc.get("alarm") or {}).get("text")
            d["power"]["critical_repairs"] = powercrit.repairs(pc)
        except Exception:
            pass
        d["starved_rows"] = sorted({r for (r, st), n in inc["rows"].items() if r and st == "starved" and n >= inc["rows"].get((r, "ok"), 0)})

        # building
        todo = [n for n in queue if plans[n].missing]
        d["build"] = {"teams": auto.get("building") or {}, "workers": auto.get("workers"),
                      "head": [f"{n} {plans[n].total - len(plans[n].missing)}/{plans[n].total}" for n in todo[:5]],
                      "unbuilt_plans": len(todo), "entities_left": sum(len(plans[n].missing) for n in todo),
                      "iron_left": round(sum(plans[n].iron for n in todo)),
                      "schedule_age": int(now - auto["schedule"]["time"]) if auto.get("schedule") else None,
                      "manual": bool((auto.get("schedule") or {}).get("manual")),
                      "pinned": (auto.get("schedule") or {}).get("pinned") or {}}
        d["rate"] = build_rate()

        # blocked plans
        blocked = []
        why = auto.get("why") or {}
        for n, left in (auto.get("skip") or {}).items():
            blocked.append(f"{n}: sits out {_dur(left)} ({why.get(n, 'failed twice')[:90]})")
        stuck = schedule.read_log()[0]
        for n, w in stuck.items():
            if n in queue and n not in (auto.get("skip") or {}):
                blocked.append(f"{n}: builders keep failing ({w[:90]})")
        for n in auto.get("starved") or []:
            if n in plans and plans[n].missing:
                blocked.append(f"{n}: waiting for materials")
        if auto.get("heal"):
            blocked.append(f"{auto['heal']['plan']}: being regenerated ({auto['heal']['command']})")
        for n in auto.get("unblock") or []:
            blocked.append(f"{n}: a rescue worker is clearing a littered spot")
        d["blocked"] = blocked
        d["waiting_research"] = sum(1 for w in later.values() if w.startswith(("research", "waits")))

        # gates: what a machine must make first
        gates = []
        for note in auto.get("defence_notes") or []:
            m = re.search(r"^(\S+): (.*?) and (.*?) waits? for (\d+) (\S+) \(depots hold (\d+)\)", note)
            if m:
                gates.append(f"{m[3]} blocked: {m[5]} {m[6]}/{m[4]} ({m[2]}; plan {m[1]})")
            elif "wait" in note:
                gates.append(note[:110])
        for n in todo[:12]:
            rich = schedule.Counter(world.depot)
            rich.update({"iron-plate": 10 ** 6, "copper-plate": 10 ** 6})
            k, stop = schedule.afford(world, rich, plans[n].missing)
            if stop:
                need = plans[n].raw.get(stop[0]) or plans[n].bill.get(stop[0]) or stop[1]
                line = f"{n} blocked after {k} of {len(plans[n].missing)}: {stop[0]} {world.depot[stop[0]]}/{need:.0f}"
                if not any(n in g for g in gates):
                    gates.append(line)
        for t in goal:
            v = world.tech[t]
            if v["trigger"] and all(world.tech[r]["done"] for r in v["requires"]):
                p = next((q for q in plans.values() if q.gives.get("trigger") == t), None)
                gates.append(f"research gate {t} (trigger {v['trigger']})" + (f": {p.name} sets it off, stands {p.total - len(p.missing)}/{p.total}" if p else ": no plan sets it off"))
        d["gates"] = gates[:6]

        # threats
        hist = _json(RUNTIME / "threat.json", [])
        evo = hist[-1][1] if hist else inc["evolution"]
        old = next((h for h in hist if h[0] >= (hist[-1][0] - TICKS_PER_HOUR)), None) if hist else None
        per_hour = (evo - old[1]) / max(1, hist[-1][0] - old[0]) * TICKS_PER_HOUR if old and hist[-1][0] > old[0] else 0
        sightings, biggest = 0, 0
        for line in _tail(LOGS / "director.log", 1500):
            m = re.match(r"(\d\d:\d\d:\d\d) enemies near: (.*)", line)
            if m and _clock_age(m[1]) <= 600:
                sightings += 1
                biggest = max([biggest] + [int(c) for c in re.findall(r"(\d+) at ", m[2])])
        alerts = [a for a in _json(RUNTIME / "alerts.json", {}).get("alerts", []) if now - a.get("time", 0) <= 600 and a.get("kind") != "nest"]
        nests = _json(RUNTIME / "threat-nests.json", [])
        d["threat"] = {"sightings_10min": sightings, "largest_group": biggest, "losses_10min": len(alerts),
                       "turrets": len(world.turrets), "dry": sum(1 for k in world.turrets if not world.turret_ammo.get(k)),
                       "evolution": round(evo, 3), "per_hour": round(per_hour, 3),
                       "medium_in_h": round((0.2 - evo) / per_hour, 1) if per_hour > 0 and evo < 0.2 else None,
                       "nests_in_cloud": sum(1 for n in nests if n.get("cloud_gap") == 0),
                       "nests_near": sum(1 for n in nests if 0 < n.get("cloud_gap", 99) <= 2)}
        a_age, a_line = _last_line(LOGS / "assault.log")
        d["assault"] = {**(auto.get("assault") or {}), "last": a_line[:90], "last_age": a_age,
                        "budget": (budget.get("allow") or {}).get("assault", {})}
        d["budget_mode"] = budget.get("mode")
        d["milestones"] = {"done": sorted(miles.get("done") or {}), "launches": launches, "rocket": auto.get("rocket")}

        # health
        hb, wb = _age(RUNTIME / "director-heartbeat"), _age(RUNTIME / "watchdog-heartbeat")
        s_age, s_line = _last_line(LOGS / "narration.log")
        c_age, _ = _last_line(LOGS / "chatter.log")
        d["health"] = {"alive": {n: _alive(p) for n, p in SERVICES.items()}, "director_heartbeat_s": None if hb is None else int(hb),
                       "watchdog_heartbeat_s": None if wb is None else int(wb),
                       "spoken_age_s": min([a for a in (s_age, c_age) if a is not None], default=None), "spoken": s_line[:60]}
        d["attention"] = attention.items()
        return d
    finally:
        world.db.close()


def build_rate(minutes=30):
    """Entities the foreman sent out to be placed per minute over the last `minutes`."""
    total = 0
    for line in _tail(LOGS / "director.log", 3000):
        m = re.match(r"(\d\d:\d\d:\d\d) build \S+: \d+ builders placing (\d+),", line)
        if m and _clock_age(m[1]) <= minutes * 60:
            total += int(m[2])
    return round(total / minutes, 1)


def render(d):
    h = d["health"]
    def mark(ok):
        return "ok" if ok else "DOWN"
    hb = h["director_heartbeat_s"]
    out = [f"FACTORIO STATUS {time.strftime('%H:%M:%S')}  game {d['tick'] / TICKS_PER_HOUR:.1f} h (tick {d['tick']})  "
           f"director {mark(h['alive']['director'])}" + (f" (beat {hb} s)" if hb is not None else "")
           + f"  watchdog {mark(h['alive']['watchdog'])}  world.db {d['db_age']} s old"]
    if d["db_age"] > 120 or (hb is not None and hb > 120):
        out.append("! the director is not keeping up: everything below may be stale")
    out.append(f"STAGE     {d['stage']}" + ("   (plan: docs/roadmap.md)" if d["roadmap"] else ""))
    for g in d["gates"]:
        out.append(f"! GATE    {g}")
    r = d["research"]
    out.append(f"RESEARCH  {r['now'] or 'NOTHING'}" + (f" {r['progress'] * 100:.0f}%" if r["progress"] is not None and r["now"] else "")
               + (f", done in {_dur(r['eta_s'])}" if r["eta_s"] else "") + f" | next: {', '.join(r['next']) or '-'} | {r['to_goal']} technologies to the rocket silo")
    s = d["science"]
    labs = s["labs"]
    out.append(f"SCIENCE   {s['per_min']}/min of {s['target']} | packs used/min: " + " ".join(f"{k} {v:g}" for k, v in s["packs"].items())
               + f" | labs {labs.get('working', 0)}/{sum(labs.values())} working")
    i, dp = d["income"], d["depot"]
    out.append(f"INCOME    iron {i['iron-plate']}/min  copper {i['copper-plate']}/min  steel {i['steel-plate']}/min  brick {i['stone-brick']}/min"
               f" | depots: iron {dp['iron-plate']}, copper {dp['copper-plate']}, steel {dp['steel-plate']}, brick {dp['stone-brick']}")
    p = d["power"]
    share = p["used_mw"] / p["capacity_mw"] if p["capacity_mw"] else 0
    out.append(("! " if share > 0.9 or p.get("alarm") else "") + f"POWER     {p['used_mw']} of {p['capacity_mw']} MW ({share:.0%})"
               + (" | power-critical repairs: " + ", ".join(f"{n} ({k} missing)" for n, k in p["critical_repairs"].items())
                  + " (bin/powercrit)" if p.get("critical_repairs") else ""))
    if p.get("alarm"):
        out.append(f"! BROWNOUT {p['alarm'][:300]}")
    try:
        from . import census
        c = census.line()
        if c:
            out.append(c)
    except Exception:
        pass
    if d["starved_rows"]:
        out.append(f"ROWS      without ingredients: {', '.join(d['starved_rows'][:8])}")
    b = d["build"]
    teams = ", ".join(f"{n} on {plan}" for plan, n in b["teams"].items()) or "nobody building"
    fm = _json(RUNTIME / "foreman.json", {})
    crew_ = ""
    if fm and time.time() - fm.get("time", 0) < 120:
        crew_ = (f" | builders {fm.get('working', 0)} working, {fm.get('walking', 0)} walking, {fm.get('waiting', 0)} waiting"
                 + (f", {fm['homebound']} going home" if fm.get("homebound") else "")
                 + f" on {fm.get('plans', 0)} plans | limit: {fm.get('limit') or 'none'}"
                 + (f" (UPS {fm['ups']:g})" if fm.get("ups") is not None else ""))
    out.append(f"BUILD     {teams} | {d['rate']} entities/min (30 min) | {b['unbuilt_plans']} plans, {b['entities_left']} entities, {b['iron_left']} iron to go" + crew_)
    out.append(f"QUEUE     {'; '.join(b['head']) or 'everything queued stands'}"
               + (" | MANUAL: the director does not write the queue" if b["manual"] else
                  f" | scheduler ran {_dur(b['schedule_age'])} ago" if b["schedule_age"] is not None else " | ! the scheduler has not run")
               + (f" | {d['waiting_research']} plans wait for research" if d["waiting_research"] else ""))
    if b["pinned"]:
        out.append("PINS      " + "; ".join(f"{k}: {json.dumps(v, ensure_ascii=False)[:100]}" for k, v in b["pinned"].items()))
    for line in d["blocked"][:6]:
        out.append(f"! BLOCKED {line}")
    t = d["threat"]
    out.append(("! " if t["dry"] or t["losses_10min"] else "") + f"THREAT    last 10 min: {t['sightings_10min']} sightings (largest group {t['largest_group']}), "
               f"{t['losses_10min']} losses | turrets {t['turrets']}, {t['dry']} dry | evolution {t['evolution']} (+{t['per_hour']}/h"
               + (f", medium biters in {t['medium_in_h']} h" if t["medium_in_h"] is not None else "") + ")"
               f" | nests: {t['nests_in_cloud']} in the cloud, {t['nests_near']} within 2 chunks")
    a = d["assault"]
    out.append(f"ASSAULT   {a.get('state') or 'not managed yet'} | budget {d['budget_mode']}: "
               f"{'go' if a['budget'].get('go') else 'no'} ({a['budget'].get('why', '-')[:70]})"
               + (f" | log {_dur(a['last_age'])} ago: {a['last']}" if a.get("last_age") is not None and a["last_age"] < 1800 else ""))
    m = d["milestones"]
    rocket = m.get("rocket") or {}
    out.append(f"MILESTONE rockets launched {m['launches']}" + (f" | silo: {rocket.get('status')}, parts {rocket.get('parts')}, satellite {rocket.get('satellite')}" if rocket.get("status") else "")
               + f" | reached: {', '.join(m['done'][-4:]) or '-'}")
    al = h["alive"]
    out.append(("! " if not (al["narrator"] and al["chatter"] and al["client"]) or (h["spoken_age_s"] or 0) > 600 else "")
               + f"STREAM    narrator {mark(al['narrator'])}, chatter {mark(al['chatter'])}, client {mark(al['client'])} | last spoken {_dur(h['spoken_age_s'])} ago")
    items = d["attention"]
    out.append(f"ATTENTION {len(items)} item" + ("s" if len(items) != 1 else "") + (" (nothing for the operator to do)" if not items else ":"))
    for n, item in enumerate(sorted(items, key=lambda i: i.get("level") != "alarm")[:8], 1):
        out.append(f" {n}. [{item['source']}, {_dur(time.time() - item['since'])}] {item['text'][:200]}")
        if item.get("command"):
            out.append(f"    run: {item['command']}")
    if len(items) > 8:
        out.append(f"    ... and {len(items) - 8} more in runtime/attention.json")
    return out


def main():
    args = sys.argv[1:]
    if args and args[0] in ("-h", "--help"):
        sys.exit(__doc__)
    d = gather()
    if "--json" in args:
        print(json.dumps(d, ensure_ascii=False, indent=1))
    else:
        print("\n".join(render(d)))
