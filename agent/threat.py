"""How dangerous the biters are right now, read from the live game (read-only, ~0.5 s).

  bin/threat            the report: evolution and its rate, nests by distance, the pollution
                        cloud against each nest, losses, turrets and ammunition, a verdict
  bin/threat line       only the one-line verdict (for the director / the stream overlay)
  bin/threat json       the raw observation plus the computed fields

The director observes every minute (director.defence): runtime/threat-nests.json feeds the
perimeter ring, the atlas and the defence generators. What to build against the threat is
decided elsewhere: the ring and outpost sites (agent/perimeter.py, agent/defense.py), the
scheduler's defence gate (agent/schedule.py), research in agent/techplan.py (tier survival).

Attacks come from nests whose chunk the pollution cloud reaches (spawners absorb pollution
and send biters toward the polluters), so `cloud` (how many chunks the nearest polluted chunk
is from the nest; 0 = the nest is being polluted) is the number to watch. Each run appends
(tick, evolution) to runtime/threat.json, which gives the measured evolution rate.
"""
import json
import math
import sqlite3
import sys

from . import rcon
from .paths import LUA, RUNTIME

HISTORY = RUNTIME / "threat.json"
NESTS = RUNTIME / "threat-nests.json"
TICKS_PER_HOUR = 60 * 3600
# Evolution at which a new enemy starts to spawn (read from the spawner prototypes, 2.1.25).
STEPS = [(0.2, "medium biters (75 hp, 4 flat armour: yellow ammo does 0.9 per bullet -> piercing)"),
         (0.25, "small spitters (range 13)"),
         (0.4, "medium spitters (range 14)"),
         (0.5, "big biters (375 hp, 8 flat armour: piercing does 0 -> lasers or uranium)")]
COMPASS = ["E", "SE", "S", "SW", "W", "NW", "N", "NE"]  # factorio y grows southwards


def compass(dx, dy):
    a = math.atan2(dy, dx)
    return COMPASS[round(a / (math.pi / 4)) % 8]


RANGE = 700          # nests and buildings further than this from spawn are left out (as in threats.lua)
CELL = 8             # our buildings in 8x8 cells
BLOCK = 8            # cells a side of the coarse blocks the nearest-building search starts from
NEAR = 24            # an enemy unit this close to a building is at our buildings
KEEP = 12            # nests reported, nearest first
NOT_BUILDINGS = ("character", "character-corpse", "corpse", "item-entity", "entity-ghost", "tile-ghost",
                 "item-request-proxy")


class Ground:
    """Our buildings and the enemy's spawners as world.db has them (the game's journal keeps it
    current), so the minute's look does not walk every entity in the game."""

    def __init__(self, buildings, spawners):
        self.cells, self.blocks = {}, {}
        for name, x, y in buildings:
            k = (math.floor(x / CELL), math.floor(y / CELL))
            self.cells.setdefault(k, []).append((x, y, name))
        for k in self.cells:
            self.blocks.setdefault((k[0] // BLOCK, k[1] // BLOCK), []).append(k)
        xs = [x for _, x, _ in buildings]
        ys = [y for _, _, y in buildings]
        self.box = [min(xs), min(ys), max(xs), max(ys)] if buildings else [0, 0, 0, 0]
        self.spawners = spawners

    def nearest(self, x, y):
        """(distance, building) of the building nearest (x, y); (None, None) with no buildings."""
        if not self.cells:
            return None, None
        side = BLOCK * CELL
        mid = lambda b: ((b[0] + 0.5) * side, (b[1] + 0.5) * side)
        far = min(math.dist((x, y), mid(b)) for b in self.blocks) + side * 1.5   # a block's corner is 0.71 side from its middle
        best, found = 1e18, None
        for b, keys in self.blocks.items():
            if math.dist((x, y), mid(b)) > far:
                continue
            for k in keys:
                if math.dist((x, y), ((k[0] + 0.5) * CELL, (k[1] + 0.5) * CELL)) > best + CELL:
                    continue
                for bx, by, name in self.cells[k]:
                    d = math.dist((x, y), (bx, by))
                    if d < best:
                        best, found = d, {"name": name, "x": bx, "y": by}
        return best, found

    def nests(self):
        """Spawners grouped into nests (within 24 tiles of a nest's first spawner), nearest our
        buildings first: [{x, y, spawners, distance, target}]."""
        groups = []
        grid = {}
        for x, y in self.spawners:
            home = None
            cx, cy = math.floor(x / 24), math.floor(y / 24)
            for i in (cx - 1, cx, cx + 1):
                for j in (cy - 1, cy, cy + 1):
                    for g in grid.get((i, j), ()):
                        if abs(g["x0"] - x) < 24 and abs(g["y0"] - y) < 24:
                            home = g
                            break
                    if home:
                        break
                if home:
                    break
            if home is None:
                home = {"x0": x, "y0": y, "pts": []}
                groups.append(home)
                grid.setdefault((cx, cy), []).append(home)
            home["pts"].append((x, y))
        out = []
        for g in groups:
            n = len(g["pts"])
            x, y = sum(p[0] for p in g["pts"]) / n, sum(p[1] for p in g["pts"]) / n
            d, target = self.nearest(x, y)
            out.append({"x": x, "y": y, "spawners": n, "distance": d, "target": target})
        out.sort(key=lambda n: n["distance"] if n["distance"] is not None else 1e9)
        return out

    def at_buildings(self, units):
        """Of the game's unit cells [{x, y, name, n}], one entry per unit within NEAR of a building."""
        out = []
        for u in units:
            d, _ = self.nearest(u["x"], u["y"])
            if d is not None and d < NEAR:
                out.extend({"x": u["x"], "y": u["y"], "name": u["name"]} for _ in range(int(u.get("n", 1))))
        return out


def ground(path=None):
    from .world import DB
    con = sqlite3.connect(f"file:{path or DB}?mode=ro", uri=True, timeout=10)
    try:
        box = (-RANGE, RANGE, -RANGE, RANGE)
        marks = ",".join("?" * len(NOT_BUILDINGS))
        buildings = con.execute(
            f"select name, x, y from entity where force = 'player' and x between ? and ? and y between ? and ?"
            f" and type not in ({marks})", box + NOT_BUILDINGS).fetchall()
        spawners = con.execute("select x, y from entity where force = 'enemy' and type = 'unit-spawner'"
                               " and x between ? and ? and y between ? and ?", box).fetchall()
    finally:
        con.close()
    return Ground(buildings, spawners)


def observe():
    g = ground()
    nests = g.nests()
    head = nests[:KEEP]
    given = "local IN = {box = {%s}, nests = {%s}}\n" % (
        ", ".join(f"{v:.1f}" for v in g.box), ", ".join(f"{{{n['x']:.2f}, {n['y']:.2f}}}" for n in head))
    obs = json.loads(rcon.lua(given + (LUA / "observe" / "threats.lua").read_text(), timeout=30))
    seen = {n["i"]: n for n in obs["nests"]}
    obs["nests"] = []
    for i, n in enumerate(head, 1):
        live = seen.get(i)
        if not live or not live["spawners"]:
            continue                     # cleared since the map last heard of it
        live.pop("i", None)
        live.pop("spawners", None)       # the grouping is the map's; the game only says it still stands
        obs["nests"].append({**n, **live, "x": n["x"], "y": n["y"]})
    obs["nest_count"] = len(nests)
    obs["base"] = {"box": g.box, "cells": len(g.cells)}
    obs["units_near_base"] = g.at_buildings(obs.pop("units_in_box", None) or [])
    try:  # the nests as last seen, for the plan generators (agent/defense.py)
        NESTS.write_text(json.dumps([{k: n.get(k) for k in ("x", "y", "spawners", "worms", "cloud_gap", "distance")}
                                     for n in obs["nests"]]))
    except OSError:
        pass
    return obs


def _history(obs):
    try:
        hist = json.loads(HISTORY.read_text())
    except (OSError, ValueError):
        hist = []
    hist = [h for h in hist if h[0] < obs["tick"]]  # a reloaded save goes back in time
    hist.append([obs["tick"], obs["evolution"]["total"], obs["pollution"]["absorbed_by_spawners"]])
    hist = [h for h in hist if h[0] >= obs["tick"] - 3 * TICKS_PER_HOUR][-400:]
    HISTORY.parent.mkdir(exist_ok=True)
    HISTORY.write_text(json.dumps(hist))
    return hist


def analyse(obs):
    ev, st = obs["evolution"], obs["settings"]
    evo = ev["total"]
    # Model: d(evo)/dt = (time_factor per second + pollution_factor * pollution per second) * (1 - evo)
    per_hour_pol = obs["pollution"]["per_minute"] * 60
    model = (st["time_factor"] * 3600 + st["pollution_factor"] * per_hour_pol) * (1 - evo)
    hist = _history(obs)
    measured = sent = None
    old = [h for h in hist if h[0] <= obs["tick"] - 10 * 3600]  # at least 10 minutes back
    if old:
        t0, e0 = old[-1][:2]
        measured = (evo - e0) / ((obs["tick"] - t0) / TICKS_PER_HOUR)
    # Pollution absorbed by spawners buys attackers: 4 per small biter (absorptions_to_join_attack, read from the game).
    hour = [h for h in hist if len(h) > 2 and h[0] >= obs["tick"] - TICKS_PER_HOUR]
    if hour and hour[0][0] < obs["tick"]:
        sent = (obs["pollution"]["absorbed_by_spawners"] - hour[0][2]) / 4
    rate = measured if measured is not None and measured > 0 else model
    steps = []
    for at, what in STEPS:
        if evo < at:
            # integrate (1 - evo) decay: evo(t) = 1 - (1 - evo0) * exp(-k t), k = rate / (1 - evo)
            k = rate / (1 - evo) if evo < 1 else 0
            hours = math.log((1 - evo) / (1 - at)) / k if k > 0 else None
            steps.append({"at": at, "what": what, "hours": hours})
    bx1, by1, bx2, by2 = obs["base"]["box"]
    cx, cy = (bx1 + bx2) / 2, (by1 + by2) / 2
    for n in obs["nests"]:
        t = n.get("target") or {"x": cx, "y": cy}
        n["dir"] = compass(n["x"] - t["x"], n["y"] - t["y"])
    lost = {k: v for k, v in obs.get("lost", {}).items() if isinstance(v, dict)}
    turrets = obs.get("turrets") or []
    near = obs.get("units_near_base") or []
    return {"evo": evo, "rate_model": model, "rate_measured": measured, "rate": rate, "steps": steps,
            "lost": lost, "turrets": turrets, "near": near, "sent": sent,
            "verdict": verdict(obs, rate, steps, lost, turrets, near, sent)}


def verdict(obs, rate, steps, lost, turrets, near, sent):
    words = []
    level = 0
    if near:
        level = 3
        xs = sum(u["x"] for u in near) / len(near)
        ys = sum(u["y"] for u in near) / len(near)
        words.append(f"ATTACK: {len(near)} biters at our buildings near ({xs:.0f},{ys:.0f})")
    recent = sum(v["recent"] for k, v in lost.items())
    if recent:
        level = max(level, 2)
        words.append("lost in the last hour: " + ", ".join(f"{v['recent']} {k}" for k, v in lost.items() if v["recent"]))
    polluted = [n for n in obs["nests"] if n["pollution"] > 0 or n["cloud_gap"] == 0]
    edge = [n for n in obs["nests"] if n["cloud_gap"] == 1]
    if polluted:
        level = max(level, 2)
        words.append("polluted nests (attacks from there): " + ", ".join(
            f"{n['dir']} ({n['x']:.0f},{n['y']:.0f}) {n['distance']:.0f} tiles" for n in polluted))
    elif edge:
        level = max(level, 1)
        words.append("cloud one chunk from: " + ", ".join(
            f"{n['dir']} ({n['x']:.0f},{n['y']:.0f})" for n in edge))
    if sent:
        level = max(level, 1)
        words.append(f"~{sent:.0f} attackers bought in the last hour")
    dry = [t for t in turrets if t["ammo"] < 5]
    if dry:
        level = max(level, 2)
        words.append(f"{len(dry)}/{len(turrets)} turrets under 5 magazines")
    if steps and steps[0]["hours"] is not None and steps[0]["hours"] < 1.5:
        level = max(level, 1)
        words.append(f"{steps[0]['what'].split(' (')[0]} in {steps[0]['hours']:.1f} h")
    head = ["quiet", "watch", "danger", "ATTACK"][level]
    evo = obs["evolution"]["total"]
    return f"{head}: evo {evo:.3f} (+{rate:.3f}/h)" + ("; " + "; ".join(words) if words else "")


def report(obs, a):
    ev, p = obs["evolution"], obs["pollution"]
    hours = obs["tick"] / TICKS_PER_HOUR
    out = [a["verdict"], "",
           f"game time {hours:.2f} h (tick {obs['tick']})",
           f"evolution {ev['total']:.4f}  = time {ev['time']:.4f} + pollution {ev['pollution']:.4f} + spawner kills {ev['spawners']:.4f}",
           "rate  model {:.4f}/h{}".format(a["rate_model"], "" if a["rate_measured"] is None
                                           else f"  measured {a['rate_measured']:.4f}/h"),
           ]
    for s in a["steps"]:
        eta = "never at this rate" if s["hours"] is None else f"in ~{s['hours']:.1f} h"
        out.append(f"  evo {s['at']:.2f} {eta}: {s['what']}")
    st = obs["settings"]
    out.append(f"expansion {'on' if st['expansion'] else 'off'}: a new nest every "
               f"{st['expansion_cooldown'][0] / 3600:.0f}-{st['expansion_cooldown'][1] / 3600:.0f} min, "
               f"up to {st['expansion_distance']} chunks from an existing one")
    out.append(f"pollution {p['per_minute']:.0f}/min, cloud {p['chunks']} chunks reaching {p['reach']:.0f} tiles "
               f"from spawn, absorbed by spawners so far {p['absorbed_by_spawners']:.1f}")
    if a["sent"] is not None:
        out.append(f"  -> ~{a['sent']:.0f} small biters' worth of attackers bought in the last hour (4 pollution each)")
    out.append("")
    out.append(f"nests ({obs['nest_count']} within 700 tiles; nearest first):")
    out.append("   dist dir  centre        spawners worms units  cloud  nearest building of ours")
    for n in obs["nests"]:
        t = n.get("target", {})
        cloud = "IN" if n["cloud_gap"] == 0 or n["pollution"] > 0 else (f"{n['cloud_gap']} ch" if n["cloud_gap"] < 99 else "-")
        out.append(f"  {n['distance']:5.0f} {n['dir']:3} ({n['x']:5.0f},{n['y']:5.0f})  {n['spawners']:8} {n['worms']:5} "
                   f"{n['units']:5}  {cloud:>5}  {t.get('name', '?')} ({t.get('x', 0):.0f},{t.get('y', 0):.0f})")
    out.append("")
    if a["lost"]:
        out.append("killed by biters (total / last hour): " + ", ".join(
            f"{k} {v['total']}/{v['recent']}" for k, v in a["lost"].items()))
    killed = {k: v for k, v in (obs.get("killed") or {}).items() if isinstance(v, dict)}
    if killed:
        out.append("we killed (total / last hour): " + ", ".join(f"{k} {v['total']}/{v['recent']}" for k, v in killed.items()))
    t = a["turrets"]
    if t:
        out.append(f"turrets {len(t)}, magazines {sum(x['ammo'] for x in t)}, lowest {min(x['ammo'] for x in t)}, "
                   f"damaged {sum(1 for x in t if x['health'] < 1)}; radars {obs['radars']}")
        out.append("  " + "  ".join(f"({x['x']:.0f},{x['y']:.0f}):{x['ammo']}" for x in t))
    else:
        out.append(f"no turrets; radars {obs['radars']}")
    if a["near"]:
        out.append("biters at our buildings: " + " ".join(f"{u['name']}@{u['x']},{u['y']}" for u in a["near"][:20]))
    return "\n".join(out)


def main():
    args = sys.argv[1:]
    cmd = args[0] if args else "report"
    obs = observe()
    a = analyse(obs)
    if cmd == "line":
        print(a["verdict"])
    elif cmd == "json":
        print(json.dumps({"observation": obs, "analysis": a}, indent=1))
    elif cmd == "report":
        print(report(obs, a))
    else:
        sys.exit(__doc__)
