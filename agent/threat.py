"""How dangerous the biters are right now, read from the live game (read-only, ~0.5 s).

  bin/threat            the report: evolution and its rate, nests by distance, the pollution
                        cloud against each nest, losses, turrets and ammunition, a verdict
  bin/threat line       only the one-line verdict (for the director / the stream overlay)
  bin/threat json       the raw observation plus the computed fields
  bin/threat next       which defence plan to queue next and which research, and why
                        (`escalate`; the director calls it every minute, see docs/defense.md)

Attacks come from nests whose chunk the pollution cloud reaches (spawners absorb pollution
and send biters toward the polluters), so `cloud` (how many chunks the nearest polluted chunk
is from the nest; 0 = the nest is being polluted) is the number to watch. Each run appends
(tick, evolution) to runtime/threat.json, which gives the measured evolution rate.
"""
import json
import math
import sys

from . import rcon
from .paths import LUA, ROOT, RUNTIME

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


# --- what to do about it -------------------------------------------------------------------

QUEUE = ROOT / "config" / "build-queue.json"
# Research for the guns, cheapest first, with the condition that calls for it.
RESEARCH = [
    # Small biters only (evo < 0.2), but attacks have started: +10% damage, +10% fire rate.
    (["physical-projectile-damage-1", "weapon-shooting-speed-1"], "attacks have started"),
    # Before medium biters (evo 0.2): their 4 flat armour eats yellow bullets (5 -> 0.9);
    # damage-2 makes a piercing bullet 11.5 -> 6.8 after armour.
    (["physical-projectile-damage-2", "weapon-shooting-speed-2"], "medium biters within 2.5 h"),
    # Big biters (evo 0.5, 8 flat armour): guns barely hurt them. Lasers need military packs
    # (a new production line) and blue packs: only if big biters come before the rocket.
    (["military-science-pack", "laser", "laser-turret"], "big biters within 3 h"),
]


def _db():
    from .world import World
    return World()


def built_fraction(name, world):
    """How much of a plan stands, from the local map (refreshed every 2 minutes)."""
    from . import defense  # noqa: F401  (registers turret and chest sizes)
    from .layout import PLANS, SIZE
    path = PLANS / f"{name}.json"
    if not path.exists():
        return 0.0
    ents = json.loads(path.read_text(encoding="utf-8"))["entities"]
    if not ents:
        return 1.0
    ok = 0
    for e in ents:
        w, h = SIZE.get(e["item"], (1, 1))
        if e.get("dir") in ("east", "west") and w != h:
            w, h = h, w
        ok += world.solid.get((round(e["x"] - w / 2), round(e["y"] - h / 2))) == e["item"]
    return ok / len(ents)


def _match(nest_xy, obs_nests, radius=30):
    return next((n for n in obs_nests if math.dist((n["x"], n["y"]), nest_xy) < radius), None)


def active(n):
    """A nest that attacks now: polluted, or near enough to our buildings anyway."""
    return n is not None and (n["pollution"] > 0 or n["cloud_gap"] == 0 or (n.get("distance") or 1e9) < 100)


def armed_builders():
    """Whether bin/build arms the builders of plans marked "armed" (the patch in docs/defense.md)."""
    try:
        return '"armed"' in (ROOT / "agent" / "build.py").read_text(encoding="utf-8")
    except OSError:
        return False


def escalate(obs=None, a=None):
    """The next defence step from the live threat: {"plan": name or None, "why": str,
    "research": [tech names, most urgent first], "drop": [plans to take out of the build
    queue], "notes": [...]}. Read-only: the caller queues (see docs/defense.md)."""
    from . import defense
    obs = obs or observe()
    a = a or analyse(obs)
    world = _db()
    try:
        queue = json.loads(QUEUE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        queue = []
    stock = {}
    for item, n in world.db.execute(
            "select item, sum(count) from stock where holder in ('iron-chest', 'wooden-chest', 'steel-chest') group by item"):
        stock[item] = n
    evo, steps = a["evo"], {s["at"]: s["hours"] for s in a["steps"]}
    hours = lambda at: 0 if evo >= at else (steps.get(at) if steps.get(at) is not None else 1e9)
    out = {"plan": None, "why": "", "research": [], "drop": [], "notes": []}
    built = {}

    def stands(name):
        if name not in built:
            built[name] = built_fraction(name, world)
        return built[name] >= 0.9

    names = sorted({p.stem for p in defense.PLAN_DIR.glob("defense-*.json")} | set(defense.META),
                   key=lambda n: (defense.meta_of(n).get("order", 50), n))
    ne = _match(defense.NE_NEST, obs["nests"])
    for name in names:
        meta = defense.meta_of(name)
        if not (defense.PLAN_DIR / f"{name}.json").exists() or stands(name):
            continue
        faced = [(f, _match(f, obs["nests"])) for f in meta.get("facing", [])]
        hot = [f for f, n in faced if active(n)]
        site = meta.get("site") or []
        site_live = [s for s in site if s in queue or built_fraction(s, world) > 0.3]
        kind = meta.get("kind")
        if kind == "creep":
            if name in queue and (not ne or not armed_builders()):
                out["drop"].append(name)
            if not ne:
                continue
            if not armed_builders():
                out["notes"].append(f"{name}: the NE nest should die before the refinery, but builders are unarmed "
                                    "(they drop the job within 18 tiles of an enemy): apply the bin/build patch "
                                    "in docs/defense.md, or kill it by hand")
                continue
            if evo >= 0.18:
                out["notes"].append(f"{name}: evolution {evo:.2f}; with medium biters near, creep only with piercing rounds")
                continue
            why = "the NE nest is 20 tiles from the refinery block; killing it now costs +0.006 evolution"
        elif kind == "piercing":
            short = {k: v for k, v in (meta.get("needs") or {}).items() if stock.get(k, 0) < v}
            if hours(0.2) > 3 and evo < 0.1:
                continue
            if short:
                out["notes"].append(f"{name}: medium biters in {hours(0.2):.1f} h and piercing rounds wait for "
                                    + ", ".join(f"{v} {k} (depots hold {stock.get(k, 0)})" for k, v in short.items()))
                continue
            why = f"medium biters in {hours(0.2):.1f} h: yellow ammo does 0.9 to them, piercing 3.6"
        elif kind == "line" and name == "defense-1-ne":
            why = "the magazine assembler and the first ammo line: everything else hangs off it"
        else:
            if not hot and not (site_live and any(n and (n.get("distance") or 1e9) < 200 for _, n in faced)):
                continue
            why = ("polluted nest(s) " + ", ".join(f"({f[0]:.0f},{f[1]:.0f})" for f in hot) if hot
                   else f"its site {', '.join(site_live)} is going up within 200 tiles of a nest")
        missing = [m for m in meta.get("after", []) if not stands(m) and m not in queue]
        if missing:
            out["notes"].append(f"{name} waits for {', '.join(missing)}")
            continue
        if name in queue:
            continue  # already waiting its turn
        short = {k: v for k, v in (meta.get("needs") or {}).items() if stock.get(k, 0) < v}
        if short:
            out["notes"].append(f"{name}: short of " + ", ".join(f"{v} {k}" for k, v in short.items()))
            continue
        out["plan"], out["why"] = name, why
        break
    # Nests that came near (expansion) and no plan faces: say so; bin/defense guards plans for them.
    faced_all = [f for n in names for f in defense.meta_of(n).get("facing", [])]
    for n in obs["nests"]:
        if (n.get("distance") or 1e9) < 120 and not any(math.dist((n["x"], n["y"]), f) < 30 for f in faced_all):
            out["notes"].append(f"nest at ({n['x']:.0f},{n['y']:.0f}) is {n['distance']:.0f} tiles from our "
                                "buildings and no plan faces it: run bin/defense guards")

    # Research.
    techs = {name: (bool(r), (req or "-").split(",")) for name, r, req in
             world.db.execute("select name, researched, requires from tech")}
    killed = sum(v.get("recent", 0) for v in (obs.get("killed") or {}).values() if isinstance(v, dict))
    calls = [killed >= 30 or evo >= 0.05 or any(active(n) for n in obs["nests"]),
             evo >= 0.12 or hours(0.2) <= 2.5,
             evo >= 0.3 and hours(0.5) <= 3]
    for (group, reason), call in zip(RESEARCH, calls):
        if not call:
            continue
        for t in group:
            done, req = techs.get(t, (False, []))
            if done or t not in techs:
                continue
            if all(r == "-" or techs.get(r, (False,))[0] or r in out["research"] for r in req):
                out["research"].append(t)
            else:
                out["notes"].append(f"{t} ({reason}) waits for " + ", ".join(
                    r for r in req if r != "-" and not techs.get(r, (False,))[0]))
    if "laser-turret" in out["research"] or any("laser" in n for n in out["notes"]):
        out["notes"].append("lasers need a military science pack line (bin/techplan rates) and blue packs")
    return out


RESEARCH_LUA = """
local f = game.forces.player
local want = {%s}
local q = {}
for _, t in pairs(f.research_queue) do q[#q + 1] = t.name end
local new, seen, added = {}, {}, {}
if q[1] then new[1] = q[1] seen[q[1]] = true end
for _, n in ipairs(want) do
  local t = f.technologies[n]
  if t and not t.researched and t.enabled and not seen[n] then
    new[#new + 1] = n seen[n] = true
    local was = false
    for _, m in ipairs(q) do if m == n then was = true end end
    if not was then added[#added + 1] = n end
  end
end
for _, m in ipairs(q) do if not seen[m] then new[#new + 1] = m seen[m] = true end end
while #new > %d do table.remove(new) end
local same = #new == #q
for i = 1, #new do if new[i] ~= q[i] then same = false end end
if not same then f.research_queue = new end
rcon.print(table.concat(added, ","))
"""


def queue_research(names, size=7):
    """Put `names` right after the current research (one small RCON call; this changes the
    game: for the director, not for read-only tools). Returns the names newly queued."""
    if not names:
        return []
    out = rcon.lua(RESEARCH_LUA % (",".join(json.dumps(n) for n in names), size)).strip()
    return [n for n in out.split(",") if n]


def describe(step):
    out = [f"next plan: {step['plan']} ({step['why']})" if step["plan"] else "next plan: none"]
    if step["research"]:
        out.append("research: " + ", ".join(step["research"]))
    if step["drop"]:
        out.append("take out of the build queue: " + ", ".join(step["drop"]))
    out += ["note: " + n for n in step["notes"]]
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
    elif cmd == "next":
        step = escalate(obs, a)
        print(describe(step))
        if "--json" in args:
            print(json.dumps(step, ensure_ascii=False))
    else:
        sys.exit(__doc__)
