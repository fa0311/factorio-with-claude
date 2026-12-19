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


def observe():
    obs = json.loads(rcon.lua((LUA / "observe" / "threats.lua").read_text(), timeout=30))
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
