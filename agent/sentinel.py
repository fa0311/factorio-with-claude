"""Sentinel: answer within seconds when something of ours is hit or destroyed.

lua/modules/sentinel.lua records deaths, damage, attack groups and new nests as the game
raises them (no scans). The director calls `Sentinel.tick` every pass (1-2 s), which

  - reads and acknowledges the new records in one cheap call;
  - finds the plan that owns each destroyed entity (an index of plans/*.json by position)
    and keeps the entity on a list until it stands again;
  - asks the director for guard turrets where an enemy destroyed or chewed on something
    and no turret covers the spot;
  - sends the two reserved workers (RESCUE; never used by the foreman): first turrets, then
    fuel for boilers that ran dry, then rebuilding and mending once the spot has been quiet
    for QUIET seconds. Turrets and fuel take a worker off a rebuild if both are out;
  - writes runtime/alerts.json for the narrator and the HUD, and logs one line per incident.

  bin/sentinel            what is pending and the last alerts (reads runtime/alerts.json)
  bin/sentinel peek       the records waiting in the game, without taking them
  bin/sentinel owner NAME X Y   which plan owns an entity
  bin/sentinel errors [--clear] script errors the Lua modules caught (their crash guard)

Every ERRORS_EVERY seconds the pass also takes the script errors the modules' crash guards kept
(storage.claude.lua_errors, and crew's own list) out of the game and logs them: a handler that
fails no longer stops the server, so this log line is the only sign of the bug.
"""
import json
import math
import os
import sys
import time
from collections import Counter

from . import crew
from .paths import ROOT, RUNTIME

PLANS = ROOT / "plans"
ALERTS = RUNTIME / "alerts.json"
RESCUE = ["まもり", "たすけ"]   # the rapid-response workers
QUIET = 15        # seconds without a hit near a spot before anyone rebuilds there
RETRY = 30        # seconds between two looks at what is still missing
TRIES = 8         # looks before a missing entity is left to the foreman alone
BATCH = 60        # entities per rescue round
RESCUE_NEST_GAP = 60   # tiles: a lost entity this near a nest is not rebuilt by a rescue worker
KEEP = 40         # alerts kept in the file
LOW, TOP, GIVE = 1, 10, 30   # a boiler at LOW coal or less starts a run; all below TOP get GIVE
# In a blackout every boiler gets a full fuel slot (one stack of coal): 30 each ran the plant ~70 s
# per boiler, too short for its drills to put coal back on the belt (user, 2026-12-20).
BLACK_GIVE = 50
COAL_EVERY = 90   # seconds between two fuel runs
POWER_TYPES = {"boiler", "generator", "offshore-pump", "pipe", "pipe-to-ground"}
ERRORS_EVERY = 60  # seconds between two reads of the Lua modules' caught errors
# Black start (outposts.NW_GATE): a power switch between the NW plant (its boilers, engines, drills
# and inserters) and the rest of the grid. When most of the plant's boilers are dry a rescue worker
# opens it by hand, fuels the plant and closes it once the island runs on its own coal.
BLACKSTART = RUNTIME / "blackstart.json"
SWITCH_EVERY = 15  # seconds between two live reads of the switch
OPEN_SHARE = 1 / 2    # the plant is down when this share of its boilers is dry (no coal, no fire); at 2/3 the
                      # hand fuel runs kept it at 60-70% dry for an hour, never opening (2026-12-20)
# Closed again when this share of its boilers holds CLOSE_FUEL coal or more for CLOSE_HOLD s: by then
# the island's drills have run at full power for two minutes and put coal on the boilers' belt.
CLOSE_FUEL, CLOSE_SHARE, CLOSE_HOLD = 2, 0.8, 120   # inserters keep only a few coal in a boiler
STEP_TIMEOUT = 180  # a worker sent to flip the switch that has not done it by then is sent again
REOPEN_AFTER = 120  # seconds after a close before the plant may be cut off again
# ...and only when the base side makes power of its own: this share of the grid's other boilers
# burns coal (coal-nw-export carries the island's surplus to them). Closed onto a dark base, the
# plant carries the whole factory alone, its drills starve and it goes dark again within minutes
# (09:48-09:50 on 2026-12-20). With no other boilers at all it closes as before.
BASE_SHARE = 0.5
WOOD_RESERVE = 40   # wood a fuel run leaves in the chests for small poles (director.WOOD_LOW cuts more)

SWITCH_LUA = r'''
local s = game.surfaces[1]
local g = helpers.json_to_table([==[%s]==])
local sw = s.find_entities_filtered{name = "power-switch", position = g.switch, radius = 1.5, force = "player"}[1]
if not sw then rcon.print("{}") return end
local out = {on = sw.power_switch_state, wired = 0}
for _, id in ipairs({defines.wire_connector_id.power_switch_left_copper, defines.wire_connector_id.power_switch_right_copper}) do
  local c = sw.get_wire_connector(id, false)
  if c and c.connection_count > 0 then out.wired = out.wired + 1 end
end
local function net(at)
  local p = s.find_entities_filtered{type = "electric-pole", position = at, radius = 0.6, force = "player"}[1]
  return p and p.electric_network_id or -1
end
out.island, out.base = net(g.island), net(g.base)
rcon.print(helpers.table_to_json(out))
'''


def read_switch(gate):
    """{on, wired (0-2), island, base (network ids of the two poles)} of the gate's switch, or {}
    when none stands. One bounded read."""
    from .rcon import lua
    pos = lambda c: {"x": c[0], "y": c[1]}
    payload = json.dumps({"switch": pos(gate["switch"]), "island": pos(gate["island"]), "base": pos(gate["base"])})
    try:
        out = json.loads(lua(SWITCH_LUA % payload, timeout=5) or "{}")
    except (OSError, ValueError):
        return None
    return out if isinstance(out, dict) else {}


def in_site(b, site):
    return site[0] <= b["x"] <= site[2] + 1 and site[1] <= b["y"] <= site[3] + 1

# The errors the crash guards of lua/modules/*.lua keep (storage.claude.lua_errors) and crew's
# own list (storage.claude.crew.lua_errors); CLEAR takes them out. A bounded read: at most 20 each.
LUA_ERRORS = r'''
local c = storage.claude or {}
local out = {}
for _, e in ipairs(c.lua_errors or {}) do out[#out + 1] = e end
local crew = c.crew
for _, e in ipairs(crew and crew.lua_errors or {}) do
  out[#out + 1] = {module = "crew", where = "worker " .. tostring(e.name), error = e.error, tick = e.tick, n = 1}
end
local dropped = c.lua_errors_dropped or 0
if CLEAR then
  c.lua_errors, c.lua_errors_dropped = nil, nil
  if crew then crew.lua_errors = nil end
end
rcon.print(helpers.table_to_json({errors = out, dropped = dropped}))
'''


def lua_errors(clear=False):
    """[{module, where, error, tick, n}] the modules caught since the last clear, and how many
    were dropped beyond the 20 kept."""
    from . import rcon
    data = json.loads(rcon.lua(f"local CLEAR = {'true' if clear else 'false'}\n" + LUA_ERRORS, timeout=5) or "{}")
    errors = data.get("errors") or []
    return (errors if isinstance(errors, list) else []), int(data.get("dropped") or 0)


def cell(x, y, size=32):
    return math.floor(x / size), math.floor(y / size)



def nests_known():
    """The nests the director last saw near us (runtime/threat-nests.json): [{x, y, ...}]."""
    try:
        return json.loads((RUNTIME / "threat-nests.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, NameError):
        return []

class Index:
    """Which plan owns the entity at a position. Rebuilt when a plan file changes."""

    def __init__(self, folder=PLANS):
        self.folder, self.stamp, self.at = folder, None, {}

    def refresh(self):
        stamp = tuple(sorted((p.name, p.stat().st_mtime) for p in self.folder.glob("*.json")))
        if stamp == self.stamp:
            return
        at = {}
        for name, _ in stamp:
            try:
                plan = json.loads((self.folder / name).read_text(encoding="utf-8"))
                for ent in plan["entities"]:
                    at.setdefault((round(ent["x"] * 2), round(ent["y"] * 2)), []).append((name[:-5], ent))
            except (OSError, ValueError, KeyError, TypeError):
                continue  # a file somebody is writing right now: next pass
        self.stamp, self.at = stamp, at

    def owner(self, name, x, y):
        """(plan name, plan entity) for an entity of that name at x,y, or None. A plan that
        holds exactly this item wins over one that holds another tier at the same place."""
        self.refresh()
        found = self.at.get((round(x * 2), round(y * 2)), [])
        exact = [f for f in found if f[1]["item"] == name]
        return (exact or found or [None])[0]


class Sentinel:
    def __init__(self, log=print, guard=None, alerts=ALERTS, index=None):
        self.log = log
        self.guard = guard            # guard(x, y, why) -> path of a turret plan, or None
        self.path = alerts
        self.index = index or Index()
        self.ack = 0
        self.missing = {}             # (x, y) -> {ent, plan, since, next, tries}
        self.hot = {}                 # 32-tile cell -> when it was last hit
        self.mend = {}                # 32-tile cell -> when damage was first seen there
        self.spots = []               # (x, y, why): places to check for turret cover
        self.turrets = []             # turret plans waiting for a rescue worker
        self.tasked = {}              # rescue worker -> what it was sent to do
        self.alerts = []
        self.counters = {}
        self.said = {}                # throttle for repeated alerts
        self.next_rebuild = 0
        self.next_coal = 0
        self.next_errors = 0
        self.power_check = False      # a power building was lost: look at the plant now
        self.dirty = True
        self.next_switch = 0
        self.switch = None            # the last live read of the black-start switch
        self.gate_path = BLACKSTART if alerts == ALERTS else alerts.with_name("blackstart.json")
        try:
            self.gate = json.loads(self.gate_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.gate = {}
        self.gate.setdefault("phase", "closed")

    # --- reading the game -----------------------------------------------------------------

    def poll(self):
        data = json.loads(crew.call("poll", self.ack, module="sentinel"))
        events = data.get("events") or []
        if isinstance(events, dict):  # an empty Lua table
            events = []
        if events:
            self.ack = max(e["id"] for e in events)
        elif data.get("seq", 0) < self.ack:
            self.ack = 0  # the module was reset: start over
        if data.get("counters") != self.counters:
            self.counters, self.dirty = data.get("counters") or {}, True
        self.tick_now = data.get("tick")
        return events

    def alert(self, kind, text, now, **extra):
        self.alerts.append({"time": int(now), "at": time.strftime("%H:%M:%S", time.localtime(now)),
                            "kind": kind, "text": text, **extra})
        del self.alerts[:-KEEP]
        self.dirty = True

    def digest(self, events, now):
        """Take the records in. Returns the plans that lost something."""
        touched = set()
        lost = {}   # 32-tile cell -> records
        for e in events:
            kind = e.get("t")
            c = cell(e.get("x", 0), e.get("y", 0))
            x, y = round(e.get("x", 0)), round(e.get("y", 0))
            by = e.get("by") or "?"
            # Worms do not come to us: whatever they hit stands in their range (an assault's
            # turret creep). That is reported, but no rescue worker is sent under their fire.
            worm = by.endswith("worm-turret")
            if kind == "died":
                enemy = e.get("by_force") == "enemy" and not worm
                owner = None if worm else self.index.owner(e["name"], e["x"], e["y"])
                if enemy:
                    self.hot[c] = now
                    self.mend.setdefault(c, now)
                    self.spots.append((x, y, f"{e['name']} destroyed by {by}"))
                if owner:
                    plan, ent = owner
                    touched.add(plan)
                    self.missing.setdefault((ent["x"], ent["y"]),
                                            {"ent": ent, "plan": plan, "since": now, "next": 0, "tries": 0})
                    if e.get("type") in POWER_TYPES or plan.startswith(("power", "coal")):
                        self.power_check = True
                lost.setdefault(c, []).append((e, owner[0] if owner else None))
            elif kind == "hurt":
                self.hot[c] = now
                if not worm:
                    self.mend.setdefault(c, now)
                if e.get("hp", 1) < 0.7 and not worm:
                    self.spots.append((x, y, f"{e['name']} under attack by {by}"))
                if now - self.said.get(("hurt", c), 0) >= 60:
                    self.said[("hurt", c)] = now
                    self.alert("hurt", f"{e['name']} at {x},{y} is under attack by {by}", now, x=x, y=y)
                    self.log(f"sentinel: {e['name']} at {x},{y} under attack by {by} ({e.get('hp', 0):.0%} health left)")
            elif kind == "worker":
                self.hot[c] = now
                self.alert("worker", f"a worker died at {x},{y} ({by})", now, x=x, y=y)
                self.log(f"sentinel: a worker died at {x},{y} ({by})")
            elif kind == "group":
                self.alert("group", f"{e.get('count', 0)} enemies set off from {x},{y}", now, x=x, y=y, count=e.get("count", 0))
                self.log(f"sentinel: attack group of {e.get('count', 0)} set off from {x},{y}")
            elif kind == "nest":
                self.alert("nest", f"enemies settled at {x},{y}", now, x=x, y=y)
                self.log(f"sentinel: new enemy base at {x},{y} ({e.get('name')})")
        for c, records in lost.items():
            names = Counter(e["name"] for e, _ in records)
            plans = sorted({p for _, p in records if p})
            orphans = sum(1 for _, p in records if not p)
            killers = sorted({e.get("by") or "?" for e, _ in records})
            x = round(sum(e["x"] for e, _ in records) / len(records))
            y = round(sum(e["y"] for e, _ in records) / len(records))
            what = ", ".join(f"{n} {name}" for name, n in names.most_common())
            self.alert("lost", f"lost {what} near {x},{y}", now, x=x, y=y, count=len(records), plans=plans, by=killers)
            self.log(f"sentinel: lost {what} near {x},{y} to {', '.join(killers)}"
                     + (f"; rebuilding from {', '.join(plans)}" if plans else "")
                     + (f"; {orphans} in no plan" if orphans else ""))
        return touched

    # --- sending the rescue workers ----------------------------------------------------------

    def free(self, status, leaving):
        """Rescue workers that can take a job: not out, done, stopped, or on the way home."""
        out = []
        for name in RESCUE:
            w = status.get(name)
            if w is None or name in leaving or w.get("error") or not (w.get("doing") or w.get("queued")):
                if self.tasked.pop(name, None):
                    self.dirty = True
                out.append(name)
        return out

    def pick(self, free, urgent=False):
        """A free worker; for urgent work, else one that is only rebuilding."""
        if free:
            return free.pop(0)
        if urgent:
            for name in RESCUE:
                if self.tasked.get(name) == "rebuild":
                    return name
        if urgent == "blackout":
            # With no power nothing else the rescue workers do helps: turrets and rebuilt pieces
            # wait for power too (2026-12-20: "no rescue worker free" while all 41 boilers stood dry).
            for name in RESCUE:
                if self.tasked.get(name) != "coal":
                    return name
        return None

    def send(self, name, cmds, kind, status, leaving):
        from . import build
        out = crew.order(name, cmds, replace=True) if name in status else "unknown"
        if out == "unknown":
            # not there (never out, or gone since the status was read: it left or died; that
            # raised "could not order ...: unknown" 118 times on 2026-12-21 and ended the pass)
            build.start([(None, None, cmds)], pool=[name])
        elif out != "ok":
            raise RuntimeError(f"could not order {name}: {out}")
        leaving.discard(name)
        self.tasked[name] = kind
        self.dirty = True

    def quiet(self, c, now):
        return all(now - self.hot.get((c[0] + i, c[1] + j), 0) >= QUIET for i in (-1, 0, 1) for j in (-1, 0, 1))

    def respond(self, status, leaving, now, power=None):
        from . import build
        free = self.free(status, leaving)
        # 1. Turrets: the director lays the plan (and queues it); a rescue worker builds it now.
        if self.spots and self.guard:
            x, y, why = self.spots.pop(0)
            self.spots = [s for s in self.spots if abs(s[0] - x) + abs(s[1] - y) >= 16]
            path = self.guard(x, y, why)
            if path:
                self.turrets.append(path)
                self.alert("guard", f"turrets ordered at {x},{y}", now, x=x, y=y)
        if self.turrets:
            name = self.pick(list(free), urgent=True)
            if name:
                path = self.turrets.pop(0)
                try:
                    _, _, jobs, left = build.prepare(path, workers=1, partial=True)
                    if jobs:
                        self.send(name, jobs[0][2], "turrets", status, leaving)
                        if name in free:
                            free.remove(name)
                        self.log(f"sentinel: {name} builds {path.stem} now")
                    elif left:
                        self.log(f"sentinel: the depots cannot pay for {path.stem} yet (the foreman has it queued)")
                except SystemExit as problem:
                    self.log(f"sentinel: {path.stem}: {' '.join(str(problem).split())[:200]}")
        # 2. Blackout: boilers without fuel while engines stand. The NW plant has its own black
        # start (a power switch); the rest of the boilers get coal as before.
        if self.blackstart(status, leaving, now, power, free):
            pass
        elif power and now >= self.next_coal and "coal" not in self.tasked.values():
            dry = [b for b in power.get("boiler_list") or [] if b["fuel"] <= LOW]
            if dry and power.get("engines"):
                self.next_coal = now + COAL_EVERY
                # Wood and digging by hand are for real trouble: a third of the boilers dry, or no power.
                serious = len(dry) * 3 >= len(power["boiler_list"]) or not power.get("made_w")
                name = self.pick(list(free), urgent="blackout" if not power.get("made_w") else True)
                cmds, note = fuel_run(power["boiler_list"], desperate=serious) if name else (None, "")
                if cmds:
                    self.send(name, cmds, "coal", status, leaving)
                    if name in free:
                        free.remove(name)
                dark = not power.get("made_w")
                text = (("BLACKOUT: " if dark else "") + f"{len(dry)} of {len(power['boiler_list'])} boilers are out of coal"
                        + (f"; {name} carries {note}" if cmds else "; no rescue worker free" if not name else f"; {note}"))
                if cmds or now - self.said.get("coal", 0) >= 600:   # nothing to carry: say it every ten minutes
                    self.said["coal"] = now
                    self.alert("blackout" if dark else "coal", text, now)
                    self.log("sentinel: " + text)
        # 3. Rebuild and mend where the fight is over.
        if now >= self.next_rebuild and free:
            entries = [m for k, m in self.missing.items() if now >= m["next"] and self.quiet(cell(*k), now)]
            cells = [c for c in self.mend if self.quiet(c, now)]
            if entries or cells:
                self.next_rebuild = now + RETRY
                entries.sort(key=lambda m: m["since"])
                jobs = self.rescue_jobs(entries[:BATCH], cells, len(free), now)
                for kind, cmds in jobs[:len(free)]:
                    self.send(free.pop(0), cmds, kind, status, leaving)
        for c in [c for c, t in self.hot.items() if now - t > 600]:
            del self.hot[c]

    # --- black start of the NW plant ---------------------------------------------------------

    def set_phase(self, phase, now, **extra):
        self.gate.update(phase=phase, since=int(now), **extra)
        self.dirty = True
        try:
            tmp = self.gate_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.gate) + "\n", encoding="utf-8")
            os.replace(tmp, self.gate_path)
        except OSError as problem:
            self.log(f"sentinel: could not write {self.gate_path.name}: {problem!r}")

    def blackstart(self, status, leaving, now, power, free, gate=None, read=None):
        """The NW plant's power switch: closed -> (plant down) opening -> open -> (the island runs
        on its own coal for CLOSE_HOLD s) closing -> closed. The switch stands closed otherwise.
        Returns True while the black start handles the fuel runs (the generic branch waits)."""
        from . import outposts
        gate = gate or outposts.nw_gate()
        if now >= self.next_switch:
            self.next_switch = now + SWITCH_EVERY
            sw = (read or read_switch)(gate)
            if sw is not None:
                self.switch = sw
        sw, phase = self.switch, self.gate.get("phase", "closed")
        if not sw or "on" not in sw:
            if phase != "closed":
                self.set_phase("closed", now)   # no switch (lost, not built yet): nothing to hold open
            return False
        boilers = [b for b in (power or {}).get("boiler_list") or [] if in_site(b, gate["site"])]
        dry = sum(1 for b in boilers if b["fuel"] <= 0 and b.get("burning", 0) <= 0)
        down = bool(boilers) and dry >= OPEN_SHARE * len(boilers)
        good = bool(boilers) and sum(b["fuel"] >= CLOSE_FUEL for b in boilers) >= CLOSE_SHARE * len(boilers)
        sx, sy = gate["switch"]
        wires = [list(gate["island"]), list(gate["base"])]

        def flip(state):
            return [{"type": "walk", "x": sx, "y": sy + 2, "radius": 1.5},
                    {"type": "toggle", "x": sx, "y": sy, "state": state, "wires": wires}]

        def go(cmds, kind, urgent=True):
            name = self.pick(list(free), urgent=urgent)
            if name:
                self.send(name, cmds, kind, status, leaving)
                if name in free:
                    free.remove(name)
            return name
        since = now - self.gate.get("since", 0)
        busy = lambda kind: kind in self.tasked.values()

        if phase == "closed":
            if not sw["on"]:
                # Open while nobody black-starts (a reload, a run that was cut short): close it.
                if not busy("switch") and now >= self.gate.get("retry", 0):
                    name = go(flip(True), "switch")
                    if name:
                        self.gate["retry"] = now + STEP_TIMEOUT
                        self.log(f"sentinel: the NW power switch is open with no black start running: {name} closes it")
                return False
            if not down or not power or now < self.gate.get("retry", 0):
                return False
            fuel, note = fuel_run(boilers, desperate=True, _one=True)
            if not fuel:
                if now - self.said.get("blackstart", 0) >= 600:
                    self.said["blackstart"] = now
                    self.log(f"sentinel: the NW plant is down, but there is nothing to start it with ({note})")
                return False
            name = go(flip(False) + fuel, "coal", urgent="blackout")
            if not name:
                return False
            self.next_coal = now + COAL_EVERY
            self.set_phase("opening", now, worker=name)
            text = (f"BLACK START: {dry} of {len(boilers)} NW boilers are dry; "
                    f"{name} opens the NW power switch and carries {note}")
            self.alert("blackout", text, now)
            self.log("sentinel: " + text)
            return True

        if phase == "opening":
            if not sw["on"]:
                self.set_phase("open", now)
                self.log("sentinel: the NW plant is cut off from the grid (power switch open): it starts on its own")
            elif since > STEP_TIMEOUT and not busy("coal"):
                self.set_phase("closed", now, retry=now + COAL_EVERY)
                self.log("sentinel: the worker did not open the NW power switch; trying again later")
            return True

        if phase == "open":
            if sw["on"]:
                self.set_phase("closed", now, retry=now + REOPEN_AFTER)   # closed by somebody else
                return False
            if sw.get("island", -1) != -1 and sw.get("island") == sw.get("base") and now - self.said.get("bypass", 0) >= 600:
                self.said["bypass"] = now
                self.log("sentinel: the NW power switch is open but the plant is still on the grid's network: a wire "
                         "bypasses the switch (bin/outposts coal-nw-1 lists the poles that do)")
                self.alert("bypass", "a wire bypasses the NW power switch", now)
            if good:
                self.gate.setdefault("good_since", now)
            else:
                self.gate.pop("good_since", None)
            home = [b for b in (power or {}).get("boiler_list") or [] if not in_site(b, gate["site"])]
            base_ok = not home or sum(b["fuel"] > 0 or b.get("burning", 0) > 0 for b in home) >= BASE_SHARE * len(home)
            if good and not base_ok and now - self.said.get("base_dark", 0) >= 600:
                self.said["base_dark"] = now
                self.log(f"sentinel: the NW plant runs on its own, but the base's boilers are dark: the switch stays "
                         f"open until {BASE_SHARE:.0%} of them burn (coal-nw-export brings them the surplus)")
            if not boilers or (good and base_ok and now - self.gate["good_since"] >= CLOSE_HOLD):
                name = go(flip(True), "switch")
                if name:
                    self.set_phase("closing", now)
                    self.gate.pop("good_since", None)
                    self.log(f"sentinel: the NW plant runs on its own coal: {name} closes the power switch")
                return True
            if not good and not busy("coal") and now >= self.next_coal:
                fuel, note = fuel_run(boilers, desperate=True, _one=True)
                name = go(fuel, "coal", urgent="blackout") if fuel else None
                if name:
                    self.next_coal = now + COAL_EVERY
                    self.log(f"sentinel: black start: more coal for the NW boilers ({note}), {name} carries it")
            return True

        if phase == "closing":
            if sw["on"]:
                self.set_phase("closed", now, retry=now + REOPEN_AFTER)
                self.alert("power", "the NW plant is back on the grid (power switch closed)", now)
                self.log("sentinel: the NW power switch is closed again: the plant feeds the grid")
                return False
            if since > STEP_TIMEOUT and not busy("switch") and go(flip(True), "switch"):
                self.set_phase("closing", now)
            return True
        self.set_phase("closed", now)
        return False

    def rescue_jobs(self, entries, cells, workers, now):
        """One look at the game: drop what stands again, then [(kind, commands)] to rebuild
        the rest from the depots and to mend the damaged entities in `cells`."""
        from . import build
        # Nothing is rebuilt under a nest (2026-12-20 12:44-12:49: four rescue workers died at
        # 293..347, 202..204 beside the east nest, rebuilding what it had just destroyed). Those
        # wait until the nest is gone (bin/assault) and are left to the foreman meanwhile.
        from . import autopilot, robots
        nests = nests_known()
        grid, pins = robots.enemy_grid(), autopilot.read_pins()   # every spawner and worm of world.db; held areas
        near = [m for m in entries if any(math.dist((m["ent"]["x"], m["ent"]["y"]), (n["x"], n["y"])) < RESCUE_NEST_GAP
                                          for n in nests)
                or robots.unsafe((m["ent"]["x"], m["ent"]["y"]), grid)
                or autopilot.held_at(m["ent"]["x"], m["ent"]["y"], pins)]
        if near:
            for m in near:
                self.missing.pop((m["ent"]["x"], m["ent"]["y"]), None)
            self.log(f"sentinel: {len(near)} lost entities lie within {RESCUE_NEST_GAP} tiles of a nest or in a held area: "
                     f"not rebuilt by rescue workers (e.g. {near[0]['ent']['item']} at {near[0]['ent']['x']},{near[0]['ent']['y']})")
            entries = [m for m in entries if m not in near]
        plan = {"name": "rescue", "entities": [dict(m["ent"]) for m in entries]}
        info = build.survey(plan, extra=["repair-pack"])
        found = info["entities"] if isinstance(info["entities"], list) else []
        keep, back = [], 0
        for i, (m, r) in enumerate(zip(entries, found)):
            key = (m["ent"]["x"], m["ent"]["y"])
            m["tries"] += 1
            if (r.get("exists") and not (r.get("rotate") or r.get("recipe"))) or r.get("upgrade"):
                del self.missing[key]
                back += 1
            elif m["tries"] > TRIES:
                del self.missing[key]
                self.log(f"sentinel: {m['ent']['item']} at {key[0]},{key[1]} ({m['plan']}) is still missing"
                         + (f" ({r['error']})" if r.get("error") else "") + "; left to the foreman")
            elif not r.get("error"):
                keep.append(i)
        if back:
            self.log(f"sentinel: {back} lost entities stand again, {len(self.missing)} still missing")
            self.alert("rebuilt", f"{back} lost entities stand again", now)
        plan["entities"], info["entities"] = [plan["entities"][i] for i in keep], [found[i] for i in keep]
        stock, jobs = build.Stock(info), []
        if plan["entities"]:
            try:
                rebuild, left = build.arrange(plan, info, stock, max(1, workers), partial=True)
            except SystemExit as problem:
                rebuild, left = [], 0
                self.log(f"sentinel: rebuild: {' '.join(str(problem).split())[:200]}")
            placing = sum(len(part) for part, _, _ in rebuild)
            for part, _, _ in rebuild:
                for i in part:
                    e = plan["entities"][i]
                    self.missing[(e["x"], e["y"])]["next"] = now + 60
            if rebuild:
                self.log(f"sentinel: rebuilding {placing} lost entities with {len(rebuild)} rescue workers"
                         + (f", {left} wait for materials" if left else ""))
                self.alert("rescue", f"rebuilding {placing} lost entities", now)
            elif left and now - self.said.get("short", 0) >= 300:
                self.said["short"] = now
                self.log(f"sentinel: the depots cannot pay for {left} lost entities yet")
            jobs += [("rebuild", cmds) for _, _, cmds in rebuild]
        if cells:
            hurt = sorted(build.damaged([{"entities": [{"x": c[0] * 32 + 1, "y": c[1] * 32 + 1} for c in cells]}]),
                          key=lambda e: -e["lost"])
            kit, mended, health = build.Kit(stock), [], 0
            for e in hurt:
                if health < e["lost"]:
                    if kit.add({"item": "repair-pack"}):
                        break
                    health += build.PACK
                health -= e["lost"]
                mended.append(e)
            waiting = bool(mended) and len(jobs) >= workers   # nobody free for it: keep the cells
            if mended and not waiting:
                route = {(e["x"], e["y"]) for e in mended}
                cmds = build.fetch(kit)
                for x, y in build.tour(build.SPAWN, list(route)):
                    cmds.append({"type": "walk", "x": x, "y": y, "radius": 4})
                    cmds.append({"type": "repair", "x": x, "y": y})
                jobs.append(("mend", cmds))
                self.log(f"sentinel: mending {len(mended)} of {len(hurt)} damaged entities with {kit.need['repair-pack']} repair packs")
            if hurt and not mended and now - self.said.get("packs", 0) >= 600:
                self.said["packs"] = now
                self.log(f"sentinel: {len(hurt)} damaged entities, but no repair packs in the depots and none can be made")
            if not waiting:
                for c in cells:  # mended, nothing to mend, or nothing to mend with: look again on the next hit
                    self.mend.pop(c, None)
        return jobs

    # --- the pass ---------------------------------------------------------------------------

    def tick(self, status, leaving, power=None, now=None):
        """One pass. Returns the plans that lost something since the last pass."""
        now = now or time.time()
        touched = self.digest(self.poll(), now)
        self.respond(status, leaving, now, power)
        if now >= self.next_errors:
            self.next_errors = now + ERRORS_EVERY
            self.script_errors(now)
        if self.dirty:
            self.write(now)
        return touched

    def script_errors(self, now):
        """Log (and alert) the script errors the Lua modules caught, and clear them in the game."""
        try:
            errors, dropped = lua_errors(clear=True)
        except (OSError, ValueError) as problem:
            self.log(f"sentinel: could not read the Lua errors: {problem!r}"[:200])
            return
        for e in errors:
            text = f"Lua error in {e.get('module')} {e.get('where')} at tick {e.get('tick')}" \
                   + (f" ({e.get('n')} times)" if (e.get("n") or 1) > 1 else "") + f": {e.get('error')}"
            self.log("sentinel: " + text[:400])
            self.alert("lua", text[:200], now)
        if dropped:
            self.log(f"sentinel: {dropped} more Lua errors were dropped (20 are kept between two reads)")

    def write(self, now):
        data = {"updated": int(now), "tick": getattr(self, "tick_now", None), "counters": self.counters,
                "missing": len(self.missing), "mend_cells": len(self.mend),
                "rescue": dict(self.tasked), "blackstart": self.gate.get("phase"), "alerts": self.alerts}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)
        self.dirty = False


# --- fuel for the boilers -------------------------------------------------------------------

DIG_SHARE = 0.05   # share of the factory's span: coal is dug by hand only this near the boilers


def fuel_sources(centre=None):
    """Chests that hold coal or wood (world.db, at most one round of live syncs old) and free
    coal tiles to dig at near `centre` (the boilers). The ore and the buildings are read in a box
    around the boilers only, through the indexes: over the whole map it joined every coal tile
    with every building and froze the director for minutes in each blackout (2026-12-19)."""
    from . import world, extent
    with world.reading() as db:
        chests = db.execute("select x, y, item, count from stock where item in ('coal', 'wood', 'solid-fuel') and holder like '%chest' "
                            "order by item, count desc").fetchall()
        ore = []
        if centre is not None:
            try:
                r = max(32.0, DIG_SHARE * extent.extent()["span"])
            except (Exception, SystemExit):
                r = 64.0
            cx, cy = centre
            tiles = db.execute("select x, y from resource where name = 'coal' and amount > 50 "
                               "and x between ? and ? and y between ? and ?", (cx - r, cx + r, cy - r, cy + r)).fetchall()
            busy = set()
            for x1, y1, x2, y2 in world.overlapping(db, (cx - r - 2, cy - r - 2, cx + r + 2, cy + r + 2), "x1, y1, x2, y2"):
                for x in range(int(x1) - 2, int(x2) + 2):
                    for y in range(int(y1) - 2, int(y2) + 2):
                        busy.add((x, y))
            ore = [(x, y) for x, y in tiles if (int(x), int(y)) not in busy]
    return chests, ore


def belt_coal(cx, cy, r=100):
    """[(x, y, coal)] of 12x12 belt patches holding coal within r of cx,cy, most first: one
    bounded live read (belts are not in world.db's stock)."""
    from .rcon import lua
    code = f"""
local cells = {{}}
for _, b in pairs(game.surfaces[1].find_entities_filtered{{area = {{{{{cx - r}, {cy - r}}}, {{{cx + r}, {cy + r}}}}},
    type = {{"transport-belt", "underground-belt", "splitter"}}, force = "player"}}) do
  local n = 0
  for i = 1, b.get_max_transport_line_index() do n = n + b.get_transport_line(i).get_item_count("coal") end
  if n > 0 then
    local k = math.floor(b.position.x / 12) .. "," .. math.floor(b.position.y / 12)
    local c = cells[k] or {{x = b.position.x, y = b.position.y, n = 0}}
    c.n = c.n + n
    cells[k] = c
  end
end
local out = {{}}
for _, c in pairs(cells) do out[#out + 1] = c end
rcon.print(helpers.table_to_json(out))"""
    try:
        cells = json.loads(lua(code) or "[]")
    except (Exception, SystemExit):
        return []
    if not isinstance(cells, list):
        return []
    return sorted(((c["x"], c["y"], c["n"]) for c in cells if c["n"] >= 10), key=lambda t: -t[2])


def fuel_run(boilers, sources=None, depots=None, desperate=True, _one=False):
    """Commands for one worker to bring fuel to every boiler below TOP: coal from chests,
    else (only when `desperate`) wood from chests, else coal dug by hand next to the plant.
    Returns (commands, note)."""
    needy = [b for b in boilers if b["fuel"] < (BLACK_GIVE if desperate else TOP)]
    if not needy:
        return None, "nothing to do"
    if desperate and sources is None and not _one:
        # In a blackout one plant at a time, the one nearest the base centre first (inside the
        # turret ring): fuel spread over every plant, or dug halfway between two plants 400
        # tiles apart, started none of them (2026-12-20: the NW plant under attack, the home
        # plant dry). Its engines bring the drills and inserters back, and they the rest.
        groups = []
        for b in needy:
            for g in groups:
                if math.dist((b["x"], b["y"]), (g[0]["x"], g[0]["y"])) <= 60:
                    g.append(b)
                    break
            else:
                groups.append([b])
        # The nearest plant that has fuel within reach (a chest, a stopped belt, ore to dig):
        # with the home coal gone the home plant has none, the NW plant stands on its patch.
        groups.sort(key=lambda g: math.dist((sum(b["x"] for b in g) / len(g), sum(b["y"] for b in g) / len(g)), (0, 0)))
        notes = []
        for g in groups:
            cmds, note = fuel_run(g, depots=depots, desperate=True, _one=True)
            if cmds:
                return cmds, note
            notes.append(note)
        return None, "; ".join(dict.fromkeys(notes))
    if sources is None:
        sources = fuel_sources((sum(b["x"] for b in needy) / len(needy), sum(b["y"] for b in needy) / len(needy)))
    chests, ore = sources
    if depots is None:
        depots = json.loads((ROOT / "config" / "depots.json").read_text())
    stands = {tuple(d["chest"]): d["stand"] for d in depots}
    give = BLACK_GIVE if desperate else GIVE
    want = give * len(needy)
    cx, cy = sum(b["x"] for b in needy) / len(needy), sum(b["y"] for b in needy) / len(needy)
    cmds, item, note = [], None, ""
    # In a blackout solid fuel first (12 MJ, three coal; 4,560 sat in chests on 2026-12-20 while
    # the plant starved), then coal, then wood above the poles' reserve.
    for kind, least in (("solid-fuel", 10), ("coal", 10), ("wood", 20)):
        if kind == "solid-fuel" and not desperate:
            continue   # kept for rocket fuel unless the grid is down
        if kind == "wood" and not desperate:
            return None, "no coal in any chest (wood and digging are kept for a blackout)"
        have = [(x, y, n) for x, y, it, n in chests if it == kind]
        # wood is the small poles' too: the fire gets only what is over the poles' reserve
        spare = sum(n for _, _, n in have) - (WOOD_RESERVE if kind == "wood" else 0)
        if spare < least:
            continue
        item, left = kind, min(spare, want * (2 if kind == "wood" else 1))   # wood burns half as long
        have.sort(key=lambda c: math.dist((c[0], c[1]), (cx, cy)))
        for x, y, n in have:
            if left <= 0:
                break
            stand = stands.get((x, y))
            cmds.append({"type": "walk", "x": stand[0], "y": stand[1], "radius": 1} if stand
                        else {"type": "walk", "x": x, "y": y, "radius": 3})
            cmds.append({"type": "take", "x": x, "y": y, "item": kind, "count": min(n, left)})
            left -= min(n, left)
        note = f"{kind} from {len(cmds) // 2} chests"
        break
    if not item and desperate:
        belts = belt_coal(cx, cy)
        if sum(n for _, _, n in belts) >= max(20, want // 3):   # a few scraps start nothing
            item, left = "coal", want
            for x, y, n in belts:
                if left <= 0:
                    break
                cmds += [{"type": "walk", "x": x, "y": y, "radius": 2},
                         {"type": "take_belt", "x": x, "y": y, "radius": 6, "item": "coal", "count": min(left, 200)}]
                left -= n
            note = f"coal off {len(cmds) // 2} stopped belts"
    if not item:
        if not ore:
            return None, "no coal or wood in any chest, on a belt near the boilers or free to dig"
        x, y = min(ore, key=lambda t: math.dist(t, (cx, cy)))
        item, count = "coal", min(want, 120)
        cmds += [{"type": "walk", "x": x + 0.5, "y": y + 0.5, "radius": 1},
                 {"type": "mine", "name": "coal", "count": count}]
        note = f"{count} coal dug by hand at {x},{y} (no coal or wood in any chest)"
    # One refuel per group of boilers; the worker walks to each boiler by itself.
    groups = []
    for b in needy:
        for g in groups:
            if math.dist((b["x"], b["y"]), (g[0]["x"], g[0]["y"])) <= 30:
                g.append(b)
                break
        else:
            groups.append([b])
    for g in groups:
        gx, gy = sum(b["x"] for b in g) / len(g), sum(b["y"] for b in g) / len(g)
        radius = max(math.dist((b["x"], b["y"]), (gx, gy)) for b in g) + 2
        cmds.append({"type": "refuel", "x": round(gx, 1), "y": round(gy, 1), "radius": round(radius, 1),
                     "item": item, "min": give if desperate else TOP, "give": give * (2 if item == "wood" else 1)})
    return cmds, note


def main():
    args = sys.argv[1:]
    if args[:1] == ["peek"]:
        print(crew.call("peek", module="sentinel"))
    elif args[:1] == ["errors"]:
        errors, dropped = lua_errors(clear="--clear" in args)
        for e in errors:
            print(f"tick {e.get('tick')}  {e.get('module')} {e.get('where')}  x{e.get('n', 1)}  {e.get('error')}")
        print(f"{len(errors)} errors" + (f", {dropped} dropped" if dropped else "") + (" (cleared)" if "--clear" in args else ""))
    elif args[:1] == ["switch"]:
        from . import outposts
        gate = outposts.nw_gate()
        try:
            phase = json.loads(BLACKSTART.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            phase = {"phase": "closed"}
        print(f"NW power switch at {gate['switch']}: live {read_switch(gate)}; black start {phase}")
    elif args[:1] == ["owner"] and len(args) == 4:
        print(Index().owner(args[1], float(args[2]), float(args[3])))
    elif not args:
        if not ALERTS.exists():
            sys.exit("no runtime/alerts.json yet: the director writes it")
        data = json.loads(ALERTS.read_text(encoding="utf-8"))
        print(f"updated {time.strftime('%H:%M:%S', time.localtime(data['updated']))}; missing {data['missing']}, "
              f"cells to mend {data['mend_cells']}, rescue {data['rescue'] or 'idle'}; counters {data['counters']}")
        for a in data["alerts"][-15:]:
            print(f"  {a['at']} {a['kind']:8} {a['text']}")
    else:
        sys.exit(__doc__)
