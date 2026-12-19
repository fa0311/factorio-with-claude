"""Keep the crew staffed and working without anyone watching.

Runs as a long-lived process (a tmux window started by bin/up). Every second it:
  - re-reads config/roster.json when it changes and hands out any edited job;
  - respawns any rostered worker that is missing and hands it its standing job;
  - re-issues a job that stopped on an error;
  - sends home any worker that is off the roster and idle, after it stores its items;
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
LOG = RUNTIME / "logs" / "director.log"
RESPAWN_DELAY = 20  # seconds a worker stays gone before being replaced
SAFE_DISTANCE = 45  # do not respawn into a fight
PLAYERS = {"Claude"}  # the streamed player is never dismissed
HOME = {"stand": (-33, -15.5), "chest": (-33.5, -17.5)}  # where idle workers hand in items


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
        if name in roster or name in PLAYERS or worker.get("doing") or worker["queued"]:
            continue
        x, y = HOME["stand"]
        cx, cy = HOME["chest"]
        crew.order(name, [
            {"type": "walk", "x": x, "y": y, "radius": 1},
            {"type": "store", "x": cx, "y": cy},
            {"type": "leave"},
        ])
        log(f"{name} has nothing to do: storing items and leaving")

    if threats:
        log("enemies near: " + ", ".join(f"{t['count']} at {t['x']},{t['y']}" for t in threats))
    return status, threats


def main():
    once = sys.argv[1:] == ["once"]
    roster, stamp = {}, 0
    missing_since, known = {}, set()
    while True:
        try:
            mtime = ROSTER.stat().st_mtime
            if mtime != stamp:
                roster, stamp = load_roster(), mtime
                log(f"roster loaded: {len(roster)} workers")
            step(roster, missing_since, known)
        except Exception as error:  # the server may be restarting; keep going
            log(f"error: {error}")
        if once:
            return
        time.sleep(1 if not known else 2)
