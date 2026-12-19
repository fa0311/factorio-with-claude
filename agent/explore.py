"""Explore: many worker scouts walking outward to find ore (script workers chart 48 tiles
around themselves; see lua/modules/crew.lua and CLAUDE.md).

  bin/explore start [N] [RANGE]   N scouts (default 256) on rays from the base, RANGE tiles out
                                  (default 1600); a supervisor keeps them going: a scout stopped by a
                                  lake or cliffs ("no path") turns 25 degrees and walks on; one that
                                  died is replaced from the base; every 5 minutes the map is scanned
                                  and the atlas rebuilt (bin/atlas patches lists what was found)
  bin/explore status              where the scouts are, how far out, iron patches known
  bin/explore stop                dismiss the scouts

Scouts are unarmed and cheap; they flee from enemies (crew.lua). State: runtime/explore.json.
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
B = ["こ", "か", "な", "の", "え", "み", "ほ", "よ", "ね", "は", "さ", "せ"]


def names(count):
    """Given names for the scouts that no other worker or tool uses."""
    from . import assault, build, gang, quartermaster
    taken = set(build.NAMES) | set(build.HELPERS) | set(quartermaster.HAULERS) | set(assault.NAMES) | set(crew.status())
    taken |= {a + b for a in gang.A for b in gang.B}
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


def save(state):
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def supervise(n, reach):
    state = {"reach": reach, "scouts": {}, "started": time.time()}
    for i, name in enumerate(names(n)):
        state["scouts"][name] = {"angle": 2 * math.pi * i / n, "turns": 0, "deaths": 0}
    save(state)
    scan = time.time() + 300
    while STATE.exists():
        workers = crew.status()
        for name, s in state["scouts"].items():
            w = workers.get(name)
            if w is None:
                if s.get("done"):
                    continue
                s["deaths"] += 1 if s.get("seen") else 0
                if s["deaths"] > 3:
                    s["done"] = "lost four times"
                    continue
                crew.spawn(name, BASE[0], BASE[1])
                crew.order(name, legs(BASE, s["angle"], reach), replace=True)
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
                crew.order(name, legs(here, s["angle"] + turn, reach), replace=True)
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
        n = int(argv[1]) if len(argv) > 1 else 256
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
        print(f"explore: {len(state['scouts'])} scouts, {done} finished, furthest {max(far, default=0):.0f} tiles, "
              f"median {sorted(far)[len(far) // 2] if far else 0:.0f}")


if __name__ == "__main__":
    main(sys.argv[1:])
