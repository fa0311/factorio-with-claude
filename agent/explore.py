"""Explore: many worker scouts walking outward to find ore (script workers chart 48 tiles
around themselves; see lua/modules/crew.lua and CLAUDE.md).

  bin/explore start [N] [RANGE]   N scouts (default 512) on rays from the base, RANGE tiles out
                                  (default 1600); a supervisor keeps them going: a scout stopped by a
                                  lake or cliffs ("no path") turns 25 degrees and walks on; one that
                                  died is replaced from the base; every 5 minutes the map is scanned
                                  and the atlas rebuilt (bin/atlas patches lists what was found)
  bin/explore status              where the scouts are, how far out, iron patches known
  bin/explore stop                dismiss the scouts

Scouts are unarmed and cheap. They never flee and never walk home (a fleeing scout leads the
biters that chase it to the factory): one that is caught is lost and a new one starts from the base. State: runtime/explore.json.
"""
import json
import math
import subprocess
import sys
import time
from pathlib import Path

from . import crew

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "runtime" / "explore.json"
LOG = ROOT / "runtime" / "logs" / "explore.log"
BASE = (-40.0, -150.0)
LEG = 32
# Scouts carry Japanese given names like every worker (never numbers or role labels).
A = ["あや", "ゆう", "みさ", "まり", "さち", "ちか", "なな", "りさ", "えり", "かな", "のり", "ひな", "まい", "ゆり", "さや", "みな",
     "あい", "れい", "ゆき", "まき", "とも", "ふみ", "よし", "はる", "あき", "みほ"]
B = ["こ", "か", "な", "の", "え", "み", "ほ", "よ", "ね", "は", "さ", "せ", "り", "ゆ", "き", "お", "と", "る", "い", "ず",
     "ら", "め", "あ", "つ", "わ", "ろ", "も", "や", "ま", "れ", "ひ", "ふ", "て", "そ", "け", "ぬ", "む", "ち", "す", "く"]


def names(count):
    """Given names for the scouts that no other worker or tool uses."""
    from . import assault, build, gang, quartermaster
    own = {a + b for a in A for b in B}
    taken = set(build.NAMES) | set(build.HELPERS) | set(quartermaster.HAULERS) | set(assault.NAMES) | set(assault.WAVE_NAMES)
    taken |= {a + b for a in gang.A for b in gang.B}
    taken |= {n for n in crew.status() if n not in own}  # a scout of an earlier run is taken over, not doubled
    out = []
    for b in B:
        for a in A:
            n = a + b
            if n not in taken and n not in out:
                out.append(n)
                if len(out) == count:
                    return out
    raise SystemExit(f"only {len(out)} names for {count} scouts: add syllables to explore.A / explore.B")


def log(text):
    with LOG.open("a", encoding="utf-8") as f:
        f.write(time.strftime("%H:%M:%S ") + text + "\n")


def legs(start, angle, reach):
    """Walk commands along a ray from `start` until `reach` tiles from the base."""
    out, (x, y) = [], start
    for _ in range(200):
        x, y = x + math.cos(angle) * LEG, y + math.sin(angle) * LEG
        out.append({"type": "walk", "x": round(x, 1), "y": round(y, 1), "radius": 4})
        if math.dist((x, y), BASE) >= reach:
            break
    return out


def known_nests():
    """Nest centres the game knows now (charted spawners and worms), as the scout tool reads them."""
    try:
        from . import scout
        return list(scout.nests_now())
    except Exception as problem:  # the scouts walk on without it
        log(f"nests: {problem}")
        return []


def route(start, angle, reach, nests, graves):
    """Walk commands toward the end of the ray, around every known nest and around the places
    where scouts died (a nest nobody has charted yet stands there): the cloud of the dead maps
    the enemy, so each wave gets further than the last."""
    from . import scout
    far = max(reach - math.dist(start, BASE), LEG)
    goal = (start[0] + math.cos(angle) * far, start[1] + math.sin(angle) * far)
    danger = [tuple(n[:2]) for n in nests] + [tuple(g) for g in graves]
    danger = [d for d in danger if math.dist(d, start) > 40]  # never refuse to leave a spot
    try:
        line = scout.plan_route(start, [goal], goal, danger, 72)[0]
        return [{"type": "brave"}] + scout.walk_orders(scout.subdivide(line, LEG)[1:], 4)
    except (Exception, SystemExit):  # no safe line (scout.plan_route exits): go straight, the scout flees by itself
        return [{"type": "brave"}] + legs(start, angle, reach)


_ups = {"tick": None, "at": 0.0, "ok": True}


def ups_ok():
    """False while the server runs under 57 ticks a second (measured between two passes)."""
    tick = int(crew.rcon.lua("rcon.print(game.tick)").strip() or 0)
    now = time.time()
    if _ups["tick"] is not None and now - _ups["at"] > 5:
        rate = (tick - _ups["tick"]) / (now - _ups["at"])
        if (rate >= 57) != _ups["ok"]:
            log(f"server at {rate:.1f} UPS: {'sending scouts again' if rate >= 57 else 'no new scouts'}")
        _ups["ok"] = rate >= 57
    _ups["tick"], _ups["at"] = tick, now
    return _ups["ok"]


def save(state):
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def supervise(n, reach):
    state = {"reach": reach, "scouts": {}, "started": time.time(), "run": f"{time.time():.0f}"}
    for i, name in enumerate(names(n)):
        state["scouts"][name] = {"angle": 2 * math.pi * i / n, "turns": 0, "deaths": 0}
    save(state)
    scan = time.time() + 300
    while STATE.exists():
        try:  # a newer `start` owns the state now: this supervisor ends
            if json.loads(STATE.read_text(encoding="utf-8")).get("run") != state["run"]:
                return
        except ValueError:
            pass
        workers = crew.status()
        nests = known_nests()
        fast = ups_ok()
        for name, s in state["scouts"].items():
            w = workers.get(name)
            if w is None:
                if s.get("done"):
                    continue
                if s.get("seen"):
                    s["deaths"] += 1
                    if s.get("at"):
                        state.setdefault("graves", []).append(s["at"])
                    s["seen"] = False
                if not fast:
                    continue  # the server is slow: no new scouts until it recovers
                crew.spawn(name, BASE[0], BASE[1])
                crew.order(name, route(BASE, s["angle"], reach, nests, state.get("graves", [])), replace=True)
                s["seen"] = True
                log(f"{name}: sent out at {math.degrees(s['angle']):.0f} deg")
                continue
            s["seen"] = True
            here = (w["x"], w["y"])
            s["at"] = [round(here[0]), round(here[1])]
            if math.dist(here, BASE) >= reach - LEG:
                if not s.get("done"):
                    s["done"] = "reached the range"
                    log(f"{name}: reached {reach} tiles at {s['at']}")
                continue
            if w.get("error") or (not w.get("doing") and not w.get("queued")):
                s["turns"] += 1
                # Turn away from the obstacle, alternating sides and widening: 25, -50, 75 ...
                turn = math.radians(25) * ((s["turns"] + 1) // 2) * (1 if s["turns"] % 2 else -1)
                crew.order(name, route(here, s["angle"] + turn, reach, nests, state.get("graves", [])), replace=True)
                log(f"{name}: {w.get('error') or 'idle'} at {s['at']}; turning {math.degrees(turn):.0f} deg")
        save(state)
        if time.time() >= scan:
            scan = time.time() + 300
            subprocess.run([str(ROOT / "bin" / "world"), "scan", "--all"], capture_output=True, timeout=600)
            out = subprocess.run([str(ROOT / "bin" / "atlas"), "build"], capture_output=True, text=True, timeout=600)
            log("atlas: " + " ".join((out.stdout or out.stderr).split())[-200:])
        time.sleep(20)


def main(argv):
    cmd = argv[0] if argv else "status"
    if cmd == "start":
        n = int(argv[1]) if len(argv) > 1 else 512
        reach = int(argv[2]) if len(argv) > 2 else 1600
        subprocess.Popen([sys.executable, "-m", "agent.explore", "_run", str(n), str(reach)], cwd=ROOT,
                         stdout=subprocess.DEVNULL, stderr=LOG.open("a"), stdin=subprocess.DEVNULL, start_new_session=True)
        print(f"explore: {n} scouts to {reach} tiles; log runtime/logs/explore.log")
    elif cmd == "_run":
        supervise(int(argv[1]), int(argv[2]))
    elif cmd == "stop":
        state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {"scouts": {}}
        STATE.unlink(missing_ok=True)
        for name in state["scouts"]:
            crew.order(name, [{"type": "leave"}], replace=True)
        print(f"explore: {len(state['scouts'])} scouts dismissed")
    else:
        if not STATE.exists():
            print("explore: not running")
            return
        state = json.loads(STATE.read_text(encoding="utf-8"))
        far = [math.dist(s["at"], BASE) for s in state["scouts"].values() if s.get("at")]
        done = sum(1 for s in state["scouts"].values() if s.get("done"))
        dead = sum(s["deaths"] for s in state["scouts"].values())
        print(f"explore: {len(state['scouts'])} scouts, {dead} lost so far, {done} finished, furthest {max(far, default=0):.0f} tiles, "
              f"median {sorted(far)[len(far) // 2] if far else 0:.0f}")


if __name__ == "__main__":
    main(sys.argv[1:])
