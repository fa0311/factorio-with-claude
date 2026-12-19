"""Garrison: armed workers who hold the outline of the factory until the turret ring stands.

  bin/garrison plan [N]     posts, squads, the arithmetic and the cost (read-only)
  bin/garrison start [N]    start the supervisor in its own tmux window (resumes from the state file)
  bin/garrison run [N]      the supervisor itself (what the tmux window runs)
  bin/garrison status       fighters per ring and post, kills, losses, ammunition, cost, UPS
  bin/garrison stop         stop the supervisor; everyone stores their items and leaves
  bin/garrison focus X Y N [MIN]   a squad of N at X,Y first, pulled from reserves and marching
                            fighters (default 60 min); `focus off` ends it

Fighters are ordinary crew workers (lua/modules/crew.lua). Each takes plates from a depot chest,
crafts its own submachine gun, light armour and magazines, arms itself, walks to its post and
waits there; an armed worker shoots whatever comes within 16 tiles and never flees. Nothing is
spawned but the worker; nothing is damaged by script. The supervisor replaces the dead, sends
fighters that run low to the nearest iron chest and back, doubles a squad that keeps losing
fighters, and sends each ring's reserve to wherever the director's log reports an attack.

State: runtime/garrison.json (the supervisor can be killed and started again at any time).
"""
import json
import math
import os
import re
import subprocess
import sys
import time

from .paths import ROOT, RUNTIME, write_atomic

STATE = RUNTIME / "garrison.json"
FOCUS = RUNTIME / "garrison-focus.json"   # bin/garrison focus X Y N: one squad where the losses are, now
LOG = RUNTIME / "logs" / "garrison.log"
DIRECTOR_LOG = RUNTIME / "logs" / "director.log"
BUDGET = RUNTIME / "budget.json"
DEPOTS = ROOT / "config" / "depots.json"

REACH = 16            # an armed worker opens fire at 16 tiles (crew.lua defend); the gun reaches 18
OVERLAP = 2           # posts that must reach every outline point
SQUAD_MIN = 6
MARGIN = 5            # a squad beats this many times the largest pack seen (the user's rule)
TIERS = (1 / 5, 3 / 5, 1.0)   # the order of filling: every post to 1x the pack, then 3x, then 5x
TURRET_RANGE = 18     # a standing gun turret covers the outline this far (the game's range)
RESPONSE = 10.0       # seconds: a reserve reaches any of its posts in this time; enemies seen closer than
                      # the ground they cover in this time (their speed from the game) are an attack
CLOUD_GAP = 2         # chunks: a nest the pollution cloud is this close to will attack
HOT_SHARE = 0.25      # ...and so will one within this share of the factory's extent
HOT_STRETCH = 1.15    # the outline within this many times a hot nest's nearest distance faces it
PACK_MIN = 50         # physics: the smallest attack group the game sends; never size for less than this
RESERVE = 0.2         # of the force stands at the ring's centre
SHARE = 0.15          # the user (2026-12-19): all military together ~30% of the plates; the assault has the other 0.15
SHARE_MAX = 0.15      # ... and never more: builders come first (growth before research and war)
GOAL, GOAL_MINUTES = 400, 60   # the user: "hundreds of fighters within the hour"
FLOOR_MINUTES = 2.0   # minutes of the factory's iron income (extent.income) the depots keep for the builders when runtime/budget.json has no reserve
FLOOR_LEAST = 1200    # ...and never less while the census is down (no income known): the floor of 2026-12-19
FRESH = 600           # seconds: an attack's weight halves every FRESH seconds (where it happens now comes first)
REPLAN_HIT = 180      # seconds: a loss at an unmanned stretch replans at most this often
UPS_MIN = 57.0
PASS = 3              # seconds between two looks
BATCH = 12            # protocol: fighters spawned per pass (one bounded RCON order each); perf.allow caps the total
KITTING_MAX = 60      # protocol: fighters crafting their kit at once (crafting queues cost script time)
MAGS, MAGS_MEDIUM = 20, 40    # magazines per fighter: before and after medium biters (evolution 0.2)
LOW_SHARE = 0.4       # resupply below this share of the kit
STEEL_MINUTES = 60    # piercing rounds only while the steel depots hold more than this many minutes of steel income
CHEST_FLOOR = 150     # game: 1.5 of an iron chest's 32 stacks of plates stay in each chest (per chest: scales with the chests)
LOSSES, LOSS_WINDOW = 3, 600  # a post that loses this many fighters in this many seconds is doubled
SQUAD_MAX = GOAL // 4   # a post doubles up to a quarter of the force the user asked for (GOAL)
HEAVY = 10.0          # attack weight of a ring in the last hour that puts it before everything else
STRONG = 3.0          # attack weight that makes a post a strong point
SORTIE_EVERY = 45     # seconds between two orders to one reserve
REPLAN = 1800         # seconds between two looks at the outline
HOLD = {"type": "wait", "ticks": 72000, "hold": True}
HOLDS = 6
LEG = 6 * REACH       # tiles per path request on a long march
COLOR = (0.85, 0.15, 0.1)
IRON = {"submachine-gun": 30, "light-armor": 40, "firearm-magazine": 4}   # checked against the game in facts()
COPPER = {"submachine-gun": 5}

# Japanese given names, built from parts no other tool uses (explore, build, assault).
A = ["けん", "しん", "じゅん", "こう", "りゅう", "しょう", "だい", "えい", "せい", "てつ", "げん", "きん", "ぎん", "そう",
     "ちゅう", "じん", "らい", "れん", "かん", "さん", "ぶん", "もん", "りん", "ぜん", "どう", "ほう", "きょう", "りょう",
     "しゅう", "ちょう", "ゆうじ", "たい", "きゅう", "しゅん", "じょう", "まん", "ばん", "へい", "かく", "とく"]
B = ["いち", "じ", "ぞう", "た", "へい", "すけ", "のすけ", "たろう", "じろう", "さく", "きち", "ま", "と", "ご", "や",
     "べえ", "のしん", "ざぶろう", "しろう", "ごろう", "まる", "のじょう", "えもん", "ざえもん", "いちろう", "さぶろう",
     "のぶ", "ひこ", "お", "き", "ひろ", "まさ", "のり", "ゆき", "あき", "はる", "とも", "かず", "たか", "みつ", "ひで",
     "ひさ", "なり", "ろう", "きちろう", "じゅうろう", "のすけまる", "たろうまる", "ぞうまる", "ひと", "や", "すけまる", "しげ",
     "とし", "かつ", "ただ", "やす", "よし", "もと", "なお"]


def other_names():
    """Names other parts of the crew use (no game needed)."""
    from . import assault, build, explore, quartermaster, sentinel
    taken = set(build.NAMES) | set(build.HELPERS) | set(quartermaster.HAULERS) | set(assault.NAMES) \
        | set(assault.WAVE_NAMES) | set(sentinel.RESCUE)
    taken |= {a + b for a in explore.A for b in explore.B}
    try:
        taken |= set(json.loads((ROOT / "config" / "roster.json").read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    return taken


def names(count, taken=()):
    """Up to `count` given names, none of them in `taken`."""
    taken, out = set(taken), []
    for b in B:
        for a in A:
            n = a + b
            if n not in taken:
                out.append(n)
                taken.add(n)
                if len(out) == count:
                    return out
    return out


def log(text):
    line = f"{time.strftime('%H:%M:%S')} {text}"
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    print(line, flush=True)


def say(text):
    try:
        subprocess.Popen([str(ROOT / "bin" / "say"), text], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


# --- the director's log: where attacks come in, how large the packs are ------------------------

RE_HIT = re.compile(r"sentinel: (\S+) at (-?\d+),(-?\d+) under attack by")
RE_LOST = re.compile(r"sentinel: lost (\d+) \S+ near (-?\d+),(-?\d+) to")
RE_GROUP = re.compile(r"sentinel: attack group of (\d+) set off from (-?\d+),(-?\d+)")
RE_DIED = re.compile(r"sentinel: a worker died at (-?\d+),(-?\d+)")
RE_NEAR = re.compile(r"(\d+) at (-?\d+),(-?\d+)")


def parse_lines(lines):
    """[{t (seconds of the day), kind: hit|lost|near|group, x, y, n}] from director log lines."""
    out = []
    for line in lines:
        try:
            t = int(line[0:2]) * 3600 + int(line[3:5]) * 60 + int(line[6:8])
        except ValueError:
            continue
        m = RE_HIT.search(line)
        if m:
            if m.group(1) != "character":
                out.append({"t": t, "kind": "hit", "x": int(m.group(2)), "y": int(m.group(3)), "n": 1})
            continue
        m = RE_LOST.search(line)
        if m:
            out.append({"t": t, "kind": "lost", "x": int(m.group(2)), "y": int(m.group(3)), "n": int(m.group(1))})
            continue
        m = RE_DIED.search(line)
        if m:
            out.append({"t": t, "kind": "died", "x": int(m.group(1)), "y": int(m.group(2)), "n": 1})
            continue
        m = RE_GROUP.search(line)
        if m:
            out.append({"t": t, "kind": "group", "x": int(m.group(2)), "y": int(m.group(3)), "n": int(m.group(1))})
            continue
        if " enemies near: " in line:
            for n, x, y in RE_NEAR.findall(line.split("enemies near: ", 1)[1]):
                out.append({"t": t, "kind": "near", "x": int(x), "y": int(y), "n": int(n)})
    return out


def recent(events, now_s, window=3600):
    return [e for e in events if (now_s - e["t"]) % 86400 <= window]


def pack_size(events):
    """The largest pack seen: enemies reported within 4 x REACH of each other at one moment."""
    best, by_t = 0, {}
    for e in events:
        if e["kind"] == "group":
            best = max(best, e["n"])
        elif e["kind"] == "near":
            by_t.setdefault(e["t"], []).append(e)
    for group in by_t.values():
        for a in group:
            best = max(best, sum(b["n"] for b in group if math.dist((a["x"], a["y"]), (b["x"], b["y"])) <= 4 * REACH))
    return best


def read_log(window=3600, limit=3_000_000):
    try:
        with DIRECTOR_LOG.open("rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - limit))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    lt = time.localtime()
    return recent(parse_lines(text.splitlines()), lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec, window)


# --- the arithmetic ------------------------------------------------------------------------------

def per_bullet(damage, bonus, resist):
    flat, pct = resist or (0, 0)
    return max(1.0, damage * (1 + bonus) - flat) * (1 - pct)


def mix(result_units, evo):
    """Share of each unit a spawner makes at this evolution (the game's spawn points, interpolated)."""
    weights = {}
    for unit, points in result_units.items():
        w = 0.0
        pts = sorted(points)
        if evo >= pts[-1][0]:
            w = pts[-1][1]
        for (e1, w1), (e2, w2) in zip(pts, pts[1:]):
            if e1 <= evo < e2:
                w = w1 + (w2 - w1) * (evo - e1) / (e2 - e1)
        if evo < pts[0][0]:
            w = 0.0
        weights[unit] = w
    total = sum(weights.values()) or 1.0
    return {u: w / total for u, w in weights.items() if w > 0}


def arithmetic(facts, pack, evo=None, ammo="firearm-magazine"):
    """What a pack needs: bullets, the fighters that must have it in range to kill it on the
    approach, and the squad sizes that follow. Everything from the game's numbers (facts)."""
    evo = facts["evo"] if evo is None else evo
    rate = 60.0 / facts["smg"]["cooldown"] * (1 + facts["bonus"]["speed"])
    share = mix(facts["spawner"], evo)
    rows, bullets, speed = {}, 0.0, 0.0
    for unit, s in share.items():
        u = facts["units"][unit]
        hit = per_bullet(facts["ammo"][ammo]["dmg"], facts["bonus"]["dmg"], u.get("phys"))
        n = math.ceil(u["hp"] / hit)
        rows[unit] = {"share": s, "hp": u["hp"], "per_bullet": hit, "bullets": n, "dps": hit * rate, "seconds": n / rate}
        bullets += s * n
        speed += s * u["speed"] * 60
    approach = REACH / speed if speed else 1.5
    need = pack * bullets / (rate * approach)
    return {"evo": evo, "ammo": ammo, "rate": rate, "units": rows, "bullets": bullets, "pack": pack,
            "approach": approach, "need": need, "wanted": need * MARGIN,
            "speed": speed, "squad": max(SQUAD_MIN, math.ceil(need * MARGIN / OVERLAP)),
            "strong": max(SQUAD_MIN, math.ceil(need * MARGIN))}


def kit(facts, evo=None, piercing=False):
    """One fighter's kit: {mags, iron, copper, steel, crafts}."""
    evo = facts["evo"] if evo is None else evo
    mags = MAGS if evo < 0.2 else MAGS_MEDIUM
    out = {"mags": mags, "ammo": "firearm-magazine", "iron": IRON["submachine-gun"] + IRON["light-armor"] + 4 * mags,
           "copper": COPPER["submachine-gun"], "steel": 0}
    if piercing:
        out.update(ammo="piercing-rounds-magazine", iron=IRON["submachine-gun"] + IRON["light-armor"] + 8 * mags,
                   copper=COPPER["submachine-gun"] + 2 * mags, steel=mags)
    return out


# --- posts -----------------------------------------------------------------------------------------

def nearest(items, at):
    return min(items, key=lambda q: math.dist((q["x"], q["y"]), at), default=None)


def extent_of(points):
    """The diagonal of the ground the factory covers: every distance that is not a weapon's
    range is taken from this, from the speeds in the game or from the nests' own distances."""
    if not points:
        return 0.0
    xs, ys = [p["x"] for p in points], [p["y"] for p in points]
    return math.hypot(max(xs) - min(xs), max(ys) - min(ys))


def hot_nests(nests, extent):
    """Nests that will send packs: the pollution cloud reaches them (or is two chunks short), or
    they lie within a quarter of the factory's extent of something of ours."""
    return [n for n in nests if (n.get("cloud_gap") if n.get("cloud_gap") is not None else 99) <= CLOUD_GAP
            or (n.get("distance") or 1e9) <= HOT_SHARE * extent]


def age_weight(e, now_s):
    """An attack counts less as it gets older: half every FRESH seconds (seconds of the day)."""
    if now_s is None:
        return 1.0
    return 0.5 ** (((now_s - e["t"]) % 86400) / FRESH)


def make_posts(points, centres, turrets, events, arith, nests=(), near=None, run=90.0, now_s=None):
    """Posts where no turret stands. A point of the outline (or of a link: ring -1) needs a squad
    when no standing gun turret reaches it, or when the attacks of the last hour came in there.
    Every such point gets OVERLAP posts within REACH. Squads: `squad` everywhere, `strong` at
    the entrances the attacks used and on the stretch nearest to each hot nest. Reserve stands
    inside the outline, at most `run` tiles (the response time at a worker's pace) from the
    posts they serve. Returns the posts in the order they are manned.

    points: [{x, y, ring}], centres: [(x, y)] per ring, turrets: [(x, y)], events: parse_lines(),
    nests: hot nests [{x, y}], near: how far out enemies count as an attack on the outline,
    now_s: the time of day in seconds (attack weights decay with age; None: the newest event)."""
    from . import perimeter
    near = near or 4 * REACH
    extent = extent_of(points)
    hits = []   # (point, weight)
    ring_hits = {}
    if now_s is None and events:
        now_s = max(e["t"] for e in events)
    for e in events:
        if e["kind"] not in ("hit", "lost", "near") or not points:
            continue
        pt = nearest(points, (e["x"], e["y"]))
        d = math.dist((pt["x"], pt["y"]), (e["x"], e["y"]))
        # What was hit or lost is ours, wherever it stands; a sighting counts within `near`.
        if d > (near if e["kind"] == "near" else max(near, HOT_SHARE * extent)):
            continue
        w = {"hit": 1.0, "lost": 3.0 * e["n"], "near": 0.05 * e["n"]}[e["kind"]] * age_weight(e, now_s)
        hits.append((pt, w, e))
        ring_hits[pt["ring"]] = ring_hits.get(pt["ring"], 0.0) + w
    posts = []
    for k in sorted({p["ring"] for p in points}):
        mine = [p for p in points if p["ring"] == k]
        need = OVERLAP if k >= 0 else 1
        open_ = []
        for p in mine:
            p["turrets"] = sum(1 for t in turrets if math.dist(t, (p["x"], p["y"])) <= TURRET_RANGE)
            attacked = any(w >= 0.5 and math.dist((q["x"], q["y"]), (p["x"], p["y"])) <= 2 * REACH for q, w, _ in hits if q["ring"] == k)
            if p["turrets"] == 0 or attacked:
                open_.append(dict(p, need=need))
        chosen, _ = perimeter.choose(open_, [], {(p["x"], p["y"]): p for p in open_}, r=REACH)
        tag = str(k) if k >= 0 else "L"
        posts += [{"id": f"{tag}:{round(c[0])},{round(c[1])}", "ring": k, "x": c[0], "y": c[1], "weight": 0.0,
                   "turrets": sum(1 for t in turrets if math.dist(t, c) <= TURRET_RANGE)} for c in chosen]
    for pt, w, e in hits:
        mine = [p for p in posts if p["ring"] == pt["ring"]]
        post = nearest(mine, (e["x"], e["y"]))
        if post:
            post["weight"] += w
    for n in nests:
        at = (n["x"], n["y"])
        first = nearest(posts, at)
        if first:
            d0 = math.dist((first["x"], first["y"]), at)
            for p in posts:   # the stretch of the outline nearest to the nest
                if math.dist((p["x"], p["y"]), at) <= d0 * HOT_STRETCH:
                    p["hot"] = True
                    p["nest"] = round(min(p.get("nest", 1e9), math.dist((p["x"], p["y"]), at)))
    for p in posts:
        p["strong"] = p["weight"] >= STRONG
        p["size"] = arith["strong"] if p["strong"] or p.get("hot") else arith["squad"]
        heavy = ring_hits.get(p["ring"], 0) >= HEAVY
        # Rings under heavy attack; then the base, then outposts, then links; within each the
        # entrances the attacks used, the stretches facing nests (nearest first), then the rest.
        p["prio"] = [0 if heavy else 1, 0 if heavy else 1 if p["ring"] == 0 else 3 if p["ring"] < 0 else 2,
                     -round(ring_hits.get(p["ring"], 0), 2) if heavy else 0,
                     0 if p["strong"] else 1 if p.get("hot") else 2, -round(p["weight"], 2), p.get("nest", 10 ** 6)]
    posts.sort(key=lambda p: p["prio"])
    # Reserve stands: greedy, each serves the posts within `run`, and stands a little inside.
    reserves = []
    for k in sorted({p["ring"] for p in posts if p["ring"] >= 0}):
        todo = [p for p in posts if p["ring"] == k]
        c = centres[k]
        while todo:
            lead = todo[0]
            d = math.dist((lead["x"], lead["y"]), c) or 1.0
            pull = min(d, 1.5 * REACH)
            x, y = lead["x"] + (c[0] - lead["x"]) * pull / d, lead["y"] + (c[1] - lead["y"]) * pull / d
            r = {"id": f"r{k}:{round(x)},{round(y)}", "ring": k, "x": round(x, 1), "y": round(y, 1), "reserve": True, "size": 0,
                 "weight": 0.0, "strong": False, "turrets": 0, "prio": [9]}
            reserves.append(r)
            for p in [p for p in todo if math.dist((p["x"], p["y"]), (lead["x"], lead["y"])) <= run]:
                p["res"] = r["id"]
                todo.remove(p)
    return posts + reserves


def reserve_size(posts, rid, counts):
    """A reserve stand's force: RESERVE of the whole, counted from the fighters at its posts."""
    out = sum(counts.get(p["id"], 0) for p in posts if p.get("res") == rid)
    return math.ceil(out * RESERVE / (1 - RESERVE))


def force(posts):
    line = sum(p["size"] for p in posts if not p.get("reserve"))
    return line + math.ceil(line * RESERVE / (1 - RESERVE))


def scale(posts, n):
    """Raise the squads until the whole force is at least n."""
    have = force(posts)
    if n and have and n > have:
        f = n / have
        for p in posts:
            if not p.get("reserve"):
                p["size"] = math.ceil(p["size"] * f)
    return posts


def wanted(posts, counts, limit=None):
    """Post ids to man next. In tiers, so that every open stretch has somebody before any squad
    is at full strength: each post in order to 1/MARGIN of its squad (what the measured pack
    needs), then to 3/MARGIN, then full. The reserve stands keep their share as the posts fill.
    counts: {post id: fighters assigned}."""
    counts = dict(counts)
    out = []
    reserves = {p["id"]: p for p in posts if p.get("reserve")}
    # Entrances under attack now (strong) first: all of them to 1x, then to 3x; then every post by tiers.
    for tier, only_strong in [(t_, True) for t_ in TIERS[:2]] + [(t_, False) for t_ in TIERS]:
        for p in posts:
            if p.get("reserve") or p.get("bad") or (only_strong and not p.get("strong")):
                continue
            goal = min(p["size"], max(SQUAD_MIN, math.ceil(p["size"] * tier)))
            while counts.get(p["id"], 0) < goal:
                r = reserves.get(p.get("res"))
                if r and not r.get("bad") and counts.get(r["id"], 0) < max(r.get("size", 0), reserve_size(posts, r["id"], counts)):
                    counts[r["id"]] = counts.get(r["id"], 0) + 1
                    out.append(r["id"])
                else:
                    counts[p["id"]] = counts.get(p["id"], 0) + 1
                    out.append(p["id"])
                if limit and len(out) >= limit:
                    return out
    return out


def focus_post(focus, posts):
    """The post an operator's focus asks for, in the ring of the nearest post, strong, first."""
    near = nearest([p for p in posts if not p.get("reserve")], (focus["x"], focus["y"]))
    ring = near["ring"] if near else 0
    res = nearest([p for p in posts if p.get("reserve") and p["ring"] == ring], (focus["x"], focus["y"]))
    return {"id": f"F:{round(focus['x'])},{round(focus['y'])}", "ring": ring, "x": float(focus["x"]), "y": float(focus["y"]),
            "size": int(focus["size"]), "weight": 99.0, "strong": True, "focus": True, "turrets": 0, "prio": [-1],
            "res": res["id"] if res else None, "ring_at": near.get("ring_at") if near else [0, 0]}


def pull(fighters, post, n, posts):
    """Names of up to n fighters to send to `post`: those within 80 tiles first, then the ones
    marching and the reserves, nearest first; never those holding an entrance under attack elsewhere."""
    by = {p["id"]: p for p in posts}
    at = (post["x"], post["y"])
    out = []
    for name, f in fighters.items():
        if f["post"] == post["id"] or f["state"] in ("kit", "resupply") or not f.get("at"):
            continue
        mine = by.get(f["post"]) or {}
        d = math.dist(f["at"], at)
        free = f["state"] == "march" or mine.get("reserve") or not f["post"] or d <= 80
        if free and (f["state"] == "march" or not (mine.get("strong") and d > 80)):
            out.append((0 if d <= 80 else 1, d, name))
    return [name for _, _, name in sorted(out)[:max(0, n)]]


def adopt(old, new):
    """After a new look at the outline: a new post takes over the nearest old one of its kind
    within 1.5 x REACH (its doubled size, its losses). Returns {old id: new id}."""
    heirs, taken = {}, set()
    for o in old:
        near = [n for n in new if bool(n.get("reserve")) == bool(o.get("reserve")) and n["id"] not in taken
                and math.dist((n["x"], n["y"]), (o["x"], o["y"])) <= 1.5 * REACH * (2 if o.get("reserve") else 1)]
        best = nearest(near, (o["x"], o["y"]))
        if best:
            taken.add(best["id"])
            heirs[o["id"]] = best["id"]
            best["size"] = max(best["size"], o["size"]) if o.get("doubled") else best["size"]
            for key in ("doubled", "lost", "lost_at", "bad"):
                if o.get(key):
                    best[key] = o[key]
    return heirs


# --- budget ------------------------------------------------------------------------------------------

def budget_step(tokens, income, stock, dt, share=SHARE, floor=FLOOR_LEAST):
    """Iron the garrison may still spend on new fighters: grows by share x income, never above
    what the depots hold over the builders' floor."""
    return min(max(0.0, stock - floor), tokens + share * income * dt / 60.0)


def share_for(income_, fighters, goal, kit_iron, minutes=GOAL_MINUTES):
    """The share of the iron income that brings the force to `goal` in `minutes`, between SHARE
    and SHARE_MAX."""
    need = max(0, goal - fighters) * kit_iron / minutes
    return min(SHARE_MAX, max(SHARE, need / max(1.0, income_)))


def floor():
    """Iron the depots keep for the plans at the head of the queue (the scheduler's reserve)."""
    try:
        return float(json.loads(BUDGET.read_text())["reserve"]["iron-plate"])
    except (OSError, ValueError, KeyError, TypeError):
        return floor_default()


def floor_default():
    """FLOOR_MINUTES of iron income, at least FLOOR_LEAST."""
    from . import extent
    return float(max(FLOOR_LEAST, extent.share("iron-plate", FLOOR_MINUTES)))


def steel_floor():
    """Steel the depots keep before piercing rounds are made: STEEL_MINUTES of steel income."""
    from . import extent
    return extent.share("steel-plate", STEEL_MINUTES)


def low_mark(mags):
    return max(4, math.ceil(mags * LOW_SHARE))


def doubled(post, now):
    """True when the post lost LOSSES fighters within LOSS_WINDOW: the squad is doubled."""
    post["lost_at"] = [t for t in post.get("lost_at", []) if now - t <= LOSS_WINDOW]
    if len(post["lost_at"]) >= LOSSES and post["size"] < SQUAD_MAX:
        post["size"] = min(SQUAD_MAX, max(SQUAD_MIN, post["size"]) * 2)
        post["doubled"] = post.get("doubled", 0) + 1
        post["lost_at"] = []
        return True
    return False


def kit_orders(site, k, post, spot):
    def fetch(d, item, n):
        return [{"type": "walk", "x": d["stand"][0], "y": d["stand"][1], "radius": 2},
                {"type": "take", "x": d["chest"][0], "y": d["chest"][1], "item": item, "count": n, "need": True}]
    cmds = fetch(site["copper"], "copper-plate", k["copper"])
    if k["steel"]:
        cmds += fetch(site["steel"], "steel-plate", k["steel"])
    cmds += fetch(site["iron"], "iron-plate", k["iron"])
    cmds += [{"type": "craft", "recipe": "iron-gear-wheel", "count": 10},
             {"type": "craft", "recipe": "submachine-gun", "count": 1},
             {"type": "craft", "recipe": "light-armor", "count": 1}]
    cmds += ammo_crafts(k["ammo"], k["mags"])
    return cmds + [{"type": "arm"}] + march(post, spot, start=site["iron"]["stand"])


def ammo_crafts(ammo, n):
    if ammo == "piercing-rounds-magazine":
        return [{"type": "craft", "recipe": "firearm-magazine", "count": 2 * n},
                {"type": "craft", "recipe": "piercing-rounds-magazine", "count": n}]
    return [{"type": "craft", "recipe": "firearm-magazine", "count": n}]


def march(post, spot=None, radius=None, start=None):
    """Walk to the post and hold. From far away the walk is cut into legs: one path request
    over the whole factory is slow for the server and often comes back with no path."""
    x, y = spot or (post["x"], post["y"])
    cmds = []
    if start:
        d = math.dist(start, (x, y))
        for i in range(1, math.ceil(d / LEG)):
            t = i * LEG / d
            cmds.append({"type": "walk", "x": round(start[0] + (x - start[0]) * t, 1), "y": round(start[1] + (y - start[1]) * t, 1),
                         "radius": LEG / 8})
    cmds.append({"type": "walk", "x": x, "y": y, "radius": radius or (8 if post.get("reserve") else 3)})
    return cmds + [{"type": "loot"}] + [HOLD] * HOLDS


def spot_of(post, i):
    """Where the i-th fighter of a post stands: a loose cluster, a few tiles across."""
    if post.get("reserve"):
        return post["x"], post["y"]
    a, r = i * 2.4, 1.2 * math.sqrt(i % 12)
    return round(post["x"] + r * math.cos(a), 1), round(post["y"] + r * math.sin(a), 1)


# --- the game ------------------------------------------------------------------------------------------

FACTS_LUA = r'''
local f = game.forces.player
local out = {tick = game.tick, evo = game.forces.enemy.get_evolution_factor(game.surfaces[1])}
local g = prototypes.item["submachine-gun"].attack_parameters
out.smg = {range = g.range, cooldown = g.cooldown}
out.ammo = {}
for _, n in ipairs{"firearm-magazine", "piercing-rounds-magazine"} do
  local dmg
  local function walk(t) if type(t) ~= "table" then return end
    for k, v in pairs(t) do if k == "damage" and type(v) == "table" and v.amount then dmg = v else walk(v) end end end
  walk(prototypes.item[n].get_ammo_type().action)
  out.ammo[n] = {dmg = dmg and dmg.amount, enabled = f.recipes[n].enabled}
end
out.units, out.spawner = {}, {}
for _, r in pairs(prototypes.entity["biter-spawner"].result_units) do
  local p = prototypes.entity[r.unit]
  local res = p.resistances and p.resistances.physical
  out.units[r.unit] = {hp = p.get_max_health(), phys = res and {res.decrease, res.percent}, speed = p.speed}
  local pts = {}
  for _, s in pairs(r.spawn_points) do pts[#pts + 1] = {s.evolution_factor, s.weight} end
  out.spawner[r.unit] = pts
end
out.recipes = {}
for _, n in ipairs{"submachine-gun", "light-armor", "firearm-magazine", "iron-gear-wheel"} do
  local ing = {}
  for _, i in pairs(f.recipes[n].ingredients) do ing[i.name] = i.amount end
  out.recipes[n] = {enabled = f.recipes[n].enabled, ing = ing}
end
out.run = prototypes.entity["character"].running_speed * 60
out.bonus = {dmg = f.get_ammo_damage_modifier("bullet"), speed = f.get_gun_speed_modifier("bullet")}
rcon.print(helpers.table_to_json(out))
'''

# One look at every fighter (the crew's own table: no search of the surface). A fighter that
# waits and is not crafting puts on its armour and loads what it carries, as `arm` does.
OBSERVE_LUA = r'''
local W = storage.claude.crew.workers
local rows = {}
local M = {"piercing-rounds-magazine", "firearm-magazine"}
for name, w in pairs(W) do
  if w.garrison and w.entity and w.entity.valid then
    local e = w.entity
    local main = e.get_main_inventory()
    local ammo = e.get_inventory(defines.inventory.character_ammo)
    local guns = e.get_inventory(defines.inventory.character_guns)
    local armor = e.get_inventory(defines.inventory.character_armor)
    if e.crafting_queue_size == 0 and not w.garrison_out then
      if armor.is_empty() and main.get_item_count("light-armor") > 0 and armor.insert{name = "light-armor", count = 1} > 0 then
        main.remove{name = "light-armor", count = 1}
      end
      if w.cmd and w.cmd.type == "wait" then
        if guns.is_empty() and main.get_item_count("submachine-gun") > 0 and guns.insert{name = "submachine-gun", count = 1} > 0 then
          main.remove{name = "submachine-gun", count = 1}
        end
        for _, m in ipairs(M) do
          local n = main.get_item_count(m)
          if n > 0 then
            local s = ammo[1]
            if s.valid_for_read and s.name ~= m and m == M[1] and main.insert{name = s.name, count = s.count} > 0 then s.clear() end
            if not s.valid_for_read or s.name == m then
              local moved = ammo.insert{name = m, count = math.min(n, 100 - (s.valid_for_read and s.count or 0))}
              if moved > 0 then main.remove{name = m, count = moved} end
            end
            break
          end
        end
      end
    end
    local mags = 0
    for _, m in ipairs(M) do mags = mags + ammo.get_item_count(m) + main.get_item_count(m) end
    rows[#rows + 1] = {name, math.floor(e.position.x), math.floor(e.position.y), math.floor(e.health), mags,
      w.cmd and w.cmd.type or "", #w.queue, w.error or "", guns.is_empty() and 0 or 1}
  end
end
local kills = 0
for name, n in pairs(game.forces.player.get_kill_count_statistics(game.surfaces[1]).input_counts) do
  if name ~= "character" then kills = kills + n end
end
local total, all = 0, {}
for n in pairs(W) do total = total + 1 all[#all + 1] = n end
rcon.print(helpers.table_to_json({rows = rows, tick = game.tick, kills = kills, workers = total, names = all,
  evo = game.forces.enemy.get_evolution_factor(game.surfaces[1])}))
'''

CHESTS_LUA = r'''
local s = game.surfaces[1]
local out = {}
for i, c in ipairs(helpers.json_to_table('%s')) do
  local chest = s.find_entities_filtered{position = {c[1], c[2]}, type = "container"}[1]
  out[i] = chest and chest.get_inventory(defines.inventory.chest).get_item_count(c[3]) or -1
end
rcon.print(helpers.table_to_json(out))
'''

DISARM_LUA = r'''
local n = 0
for name, w in pairs(storage.claude.crew.workers) do
  if w.garrison and w.entity and w.entity.valid then
    w.garrison_out = true
    local e = w.entity
    local main = e.get_main_inventory()
    for _, id in pairs{defines.inventory.character_guns, defines.inventory.character_ammo, defines.inventory.character_armor} do
      local slot = e.get_inventory(id)
      for _, stack in pairs(slot.get_contents()) do
        local moved = main.insert{name = stack.name, count = stack.count}
        if moved > 0 then slot.remove{name = stack.name, count = moved} end
      end
    end
    n = n + 1
  end
end
rcon.print(n)
'''


class Game:
    """The few RCON calls the garrison makes; every one is bounded by the crew's own table or by
    a list of chest positions."""

    def __init__(self):
        from . import crew, rcon
        self.crew, self.rcon = crew, rcon

    def json(self, code):
        out = self.rcon.lua(code).strip()
        if not out.startswith(("{", "[")):
            out = self.rcon.lua(code).strip()  # the first /sc after a server start only prints a warning
        return json.loads(out)

    def facts(self):
        return self.json(FACTS_LUA)

    def observe(self):
        o = self.json(OBSERVE_LUA)
        rows = o["rows"] if isinstance(o["rows"], list) else []
        o["rows"] = {r[0]: {"x": r[1], "y": r[2], "hp": r[3], "mags": r[4], "doing": r[5], "queued": r[6],
                            "error": r[7], "gun": r[8]} for r in rows}
        return o

    def chests(self, wanted):
        """Counts for [(x, y, item)], 60 chests a call; -1 where no chest stands."""
        out = []
        for i in range(0, len(wanted), 60):
            got = self.json(CHESTS_LUA % json.dumps([[c[0], c[1], c[2]] for c in wanted[i:i + 60]]))
            out += got if isinstance(got, list) else []
        return out

    def enlist(self, name, x, y, orders):
        code = (f'local r = remote.call("claude", "call", "crew", "spawn", "{name}", {x}, {y}, {{{COLOR[0]}, {COLOR[1]}, {COLOR[2]}}}) '
                f'if r == "ok" then storage.claude.crew.workers["{name}"].garrison = true '
                f'remote.call("claude", "call", "crew", "order", "{name}", [==[\n{json.dumps(orders)}]==], false, false) end rcon.print(r)')
        return self.rcon.lua(code).strip()

    def order(self, name, orders, replace=True):
        return self.crew.order(name, orders, replace, False)

    def disarm(self):
        return self.rcon.lua(DISARM_LUA).strip()


def sources():
    """Chests the fighters pay from: the plate depots of config/depots.json."""
    out, seen = [], set()
    try:
        depots = json.loads(DEPOTS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        depots = []
    for d in depots:
        if d.get("item") in ("iron-plate", "copper-plate", "steel-plate"):
            out.append({"item": d["item"], "chest": d["chest"], "stand": d["stand"]})
            seen.add(tuple(d["chest"]))
        elif "item" not in d:   # a general chest (leftovers handed in): whatever plates it holds
            out += [{"item": item, "chest": d["chest"], "stand": d["stand"]} for item in ("iron-plate", "copper-plate")]
    return out


def depot_sites(game):
    """The plate chests with what they hold now."""
    depots = sources()
    counts = game.chests([(d["chest"][0], d["chest"][1], d["item"]) for d in depots])
    for d, n in zip(depots, counts):
        d["n"] = n
    by = {k: [d for d in depots if d["item"] == k and d["n"] >= 0] for k in ("iron-plate", "copper-plate", "steel-plate")}
    return {"iron": by["iron-plate"], "copper": by["copper-plate"], "steel": by["steel-plate"],
            "iron_total": sum(d["n"] for d in by["iron-plate"]),
            "copper_total": sum(d["n"] for d in by["copper-plate"]), "steel_total": sum(d["n"] for d in by["steel-plate"])}


def pick_site(depots, k, post, bad=()):
    """Where a fighter for `post` gets its kit: copper first (5 plates), then the iron chest that
    makes the walk copper -> iron -> post shortest, among chests that keep CHEST_FLOOR."""
    at = (post["x"], post["y"])
    best = None
    for cu in depots["copper"]:
        if cu["n"] < k["copper"] + 20:
            continue
        if tuple(cu["chest"]) in bad:
            continue
        for fe in depots["iron"]:
            if fe["n"] < k["iron"] + CHEST_FLOOR or tuple(fe["chest"]) in bad:
                continue
            walk = math.dist(cu["chest"], fe["chest"]) + math.dist(fe["chest"], at)
            if best is None or walk < best[0]:
                best = (walk, cu, fe)
    if not best:
        return None
    st = min(depots["steel"], key=lambda c: math.dist(c["chest"], best[1]["chest"]), default=None)
    if k["steel"] and (not st or st["n"] < k["steel"]):
        return None
    return {"iron": best[2], "copper": best[1], "steel": st}


def income():
    try:
        return float(json.loads(BUDGET.read_text())["income"]["iron-plate"])
    except (OSError, ValueError, KeyError, TypeError):
        return 2500.0


def survey(events, arith, facts=None):
    """The footprint of everything built and queued as bin/perimeter computes it (local map and
    plans: no RCON), its outline and links, and the posts where no turret stands."""
    from . import perimeter
    site = perimeter.Site()
    out = perimeter.outline(site)
    pts = [{"x": p["x"], "y": p["y"], "ring": p["ring"]} for p in perimeter.demands(site, out)]
    pts += [{"x": perimeter.centre(c)[0], "y": perimeter.centre(c)[1], "ring": -1} for c in out["links"]]
    centres = [r["centre"] for r in out["rings"]]
    extent = extent_of(pts)
    run = RESPONSE * (facts["run"] if facts else 9.0)
    near = RESPONSE * arith["speed"]
    nests = hot_nests(site.nests, extent)
    lt = time.localtime()
    posts = make_posts(pts, centres, site.standing, events, arith, nests, near, run, lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec)
    for p in posts:
        c = centres[p["ring"]] if p["ring"] >= 0 else (0, 0)
        p["ring_at"] = [round(c[0]), round(c[1])]
    info = {"points": len(pts), "open": sum(1 for p in pts if p.get("turrets") == 0), "links": len(out["links"]), "extent": round(extent),
            "near": round(near), "run": round(run), "nests": len(nests), "turrets": len(site.standing)}
    return posts, info


def load():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save(state):
    state["saved"] = time.time()
    write_atomic(STATE, json.dumps(state, ensure_ascii=False, indent=0) + "\n")


def piercing_ok(facts, depots):
    return bool(facts["ammo"]["piercing-rounds-magazine"]["enabled"]) and depots["steel_total"] >= steel_floor()


def draft(n, game):
    facts = game.facts()
    events = read_log()
    pack = max(PACK_MIN, pack_size(events))
    depots = depot_sites(game)
    ammo = "piercing-rounds-magazine" if piercing_ok(facts, depots) else "firearm-magazine"
    arith = arithmetic(facts, pack, ammo=ammo)
    posts, info = survey(events, arith, facts)
    need = force(posts)
    scale(posts, n)
    return {"facts": facts, "events": events, "pack": pack, "depots": depots, "arith": arith, "posts": posts,
            "info": info, "need": need, "force": force(posts), "kit": kit(facts, piercing=ammo != "firearm-magazine")}


def describe(d, n):
    f, a, k = d["facts"], d["arith"], d["kit"]
    out = [f"GARRISON PLAN  evolution {f['evo']:.3f}, largest pack in the last hour {d['pack']} (floor {PACK_MIN})"]
    out.append(f"gun: submachine gun, range {f['smg']['range']} (fire opens at {REACH}), {a['rate']:.1f} shots/s "
               f"(cooldown {f['smg']['cooldown']} ticks, +{f['bonus']['speed']:.0%}); bullet damage +{f['bonus']['dmg']:.0%}")
    for label, evo, ammo in (("now", f["evo"], a["ammo"]), ("medium biters (evo 0.30), firearm", 0.3, "firearm-magazine"),
                             ("medium biters (evo 0.30), piercing", 0.3, "piercing-rounds-magazine")):
        b = arithmetic(f, d["pack"], evo, ammo)
        units = "; ".join(f"{u} {r['share']:.0%}: hp {r['hp']:.0f}, {r['per_bullet']:.1f}/bullet -> {r['bullets']} bullets, "
                          f"{r['dps']:.0f} dps, {r['seconds']:.2f} s each" for u, r in b["units"].items())
        out.append(f"  {label}: {units}")
        out.append(f"    pack {b['pack']} x {b['bullets']:.1f} bullets = {b['pack'] * b['bullets']:.0f}; they cross {REACH} tiles in "
                   f"{b['approach']:.2f} s -> {b['need']:.1f} fighters in range kill it on the approach, x{MARGIN} = {b['wanted']:.0f}; "
                   f"squad {b['squad']}, strong point {b['strong']} ({OVERLAP} posts reach every point)")
    line = [p for p in d["posts"] if not p.get("reserve")]
    i = d["info"]
    out.append(f"factory: extent {i['extent']} tiles, {i['points']} outline and link points ({i['links']} on links), {i['turrets']} turrets stand; "
               f"{i['open']} points ({i['open'] * 4} tiles) have no turret in range {TURRET_RANGE}; {i['nests']} hot nests")
    out.append(f"distances: enemies within {i['near']} tiles of the outline are an attack ({RESPONSE:.0f} s at their speed), "
               f"a reserve stand serves posts within {i['run']} tiles ({RESPONSE:.0f} s at a worker's pace)")
    out.append(f"posts: {len(line)} (every open point within {REACH} of {OVERLAP} posts), {sum(1 for p in line if p['strong'])} at entrances "
               f"the attacks used, {sum(1 for p in line if p.get('hot'))} facing hot nests, {len(d['posts']) - len(line)} reserve stands")
    for k_ in sorted({p["ring"] for p in line}):
        mine = [p for p in line if p["ring"] == k_]
        c = mine[0]["ring_at"]
        out.append(f"  {'ring %d at (%d,%d)' % (k_, c[0], c[1]) if k_ >= 0 else 'links'}: {len(mine)} posts, {sum(p['size'] for p in mine)} fighters, "
                   f"{sum(1 for p in mine if p['strong'])} entrances, {sum(1 for p in mine if p.get('hot'))} facing nests, "
                   f"attack weight {sum(p['weight'] for p in mine):.1f}, first at place {min(d['posts'].index(p) for p in mine) + 1}")
    out.append(f"fighters: max(N={n or 0}, needed {d['need']}) = {d['force']} ({RESERVE:.0%} of them in reserve at the ring centres)")
    out.append(f"kit per fighter: submachine gun + light armour + {k['mags']} {k['ammo']} = {k['iron']} iron, {k['copper']} copper"
               + (f", {k['steel']} steel" if k["steel"] else "") + f"; total {d['force'] * k['iron']} iron, {d['force'] * k['copper']} copper")
    dp, inc, fl = d["depots"], income(), floor()
    sh = share_for(inc, 0, min(GOAL, d["force"]), k["iron"])
    now_ = max(0, dp["iron_total"] - fl) / k["iron"]
    out.append(f"depots: {dp['iron_total']} iron, {dp['copper_total']} copper, {dp['steel_total']} steel; income {inc:.0f} iron/min. "
               f"Floor {fl:.0f} kept for the builders; share {sh:.0%} (to {min(GOAL, d['force'])} in {GOAL_MINUTES} min, {SHARE:.0%}..{SHARE_MAX:.0%}): "
               f"{int(now_)} fighters now, {sh * inc / k['iron']:.1f} more per minute "
               f"-> {min(GOAL, d['force'])} in {max(0, min(GOAL, d['force']) - now_) / max(0.1, sh * inc / k['iron']):.0f} min "
               f"(if the depots' inflow keeps up)")
    out.append(f"names: {len(names(10 ** 6, other_names()))} free given names (the force is capped there and by UPS < {UPS_MIN:.0f})")
    return "\n".join(out)


# --- the supervisor ----------------------------------------------------------------------------------------

class Supervisor:
    def __init__(self, n=0, game=None):
        self.game = game or Game()
        self.state = load()
        s = self.state
        s.setdefault("fighters", {})
        s.setdefault("posts", [])
        s.setdefault("spent", {"iron": 0, "copper": 0, "steel": 0})
        s.setdefault("lost", 0)
        s.setdefault("enlisted", 0)
        s.setdefault("share", SHARE)
        if n:
            s["n"] = n
        if "--replan" in sys.argv:
            s["planned"] = 0
        s.setdefault("n", 0)
        s["pid"] = os.getpid()
        self.facts = None
        self.depots = None
        self.depots_at = 0
        self.ups = {"tick": None, "at": 0.0, "rate": 60.0}
        self.log_at = None
        self.sorties = {}
        self.deaths = []    # [time, x, y] from the director's log, to tell the dead from those sent home
        self.bad = {}       # chest -> until: its stand could not be reached
        self.noted = {}
        self.alive = set()   # every crew worker's name in the game: a new fighter never takes one
        self.hit_at = 0

    # -- planning
    def replan(self, first=False):
        s = self.state
        self.facts = self.game.facts()
        events = read_log()
        pack = max(PACK_MIN, pack_size(events))
        self.refresh_depots(force_=True)
        ammo = "piercing-rounds-magazine" if piercing_ok(self.facts, self.depots) else "firearm-magazine"
        arith = arithmetic(self.facts, pack, ammo=ammo)
        posts, info = survey(events, arith, self.facts)
        fp = self.focus_live()
        if fp:
            posts.insert(0, focus_post(fp, posts))
        s["info"] = info
        scale(posts, s["n"])
        heirs = adopt(s["posts"], posts)
        ids = {p["id"] for p in posts}
        for f in s["fighters"].values():
            new = heirs.get(f["post"], f["post"] if f["post"] in ids else None)
            if new != f["post"]:
                f["post"], f["moved"] = new, True
        s["posts"], s["planned"], s["pack"], s["ammo"] = posts, time.time(), pack, ammo
        s["retired"] = [n for n in s.get("retired", []) if n in self.alive]
        s["kit"] = kit(self.facts, piercing=ammo != "firearm-magazine")
        log(f"plan: {len([p for p in posts if not p.get('reserve')])} posts, force {force(posts)}, pack {pack}, evolution "
            f"{self.facts['evo']:.3f}, squad {arith['squad']} / strong {arith['strong']}, {ammo}, kit {s['kit']['iron']} iron; "
            f"extent {info['extent']}, {info['open']} open points, near {info['near']}, run {info['run']}")

    def focus_live(self):
        try:
            fp = json.loads(FOCUS.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return fp if fp.get("until", 0) > time.time() else None

    def focus(self, now):
        """An operator's focus (bin/garrison focus): its post goes first and fighters are pulled to it."""
        s, fp = self.state, self.focus_live()
        key = (fp or {}).get("at")
        if key == s.get("focus_at"):
            if not fp and any(p.get("focus") for p in s["posts"]):
                s["posts"] = [p for p in s["posts"] if not p.get("focus")]
                for f in s["fighters"].values():
                    if f["post"] and f["post"].startswith("F:"):
                        f["post"] = None
                log("focus over: its fighters take the first open posts")
            return
        s["focus_at"] = key
        s["posts"] = [p for p in s["posts"] if not p.get("focus")]
        if not fp:
            return
        post = focus_post(fp, s["posts"])
        s["posts"].insert(0, post)
        have = sum(1 for f in s["fighters"].values() if f["post"] == post["id"])
        sent = pull(s["fighters"], post, post["size"] - have, s["posts"])
        for i, name in enumerate(sent):
            f = s["fighters"][name]
            f["post"], f["slot"], f["moved"] = post["id"], have + i, True
        log(f"FOCUS {post['id']}: squad of {post['size']} in ring {post['ring']}, {len(sent)} fighters pulled there now "
            f"(marching, reserves, nearby), the rest enlisted first; until {time.strftime('%H:%M', time.localtime(fp['until']))}")
        say(f"守備隊を{len(sent)}人、襲われている鉱山へ走らせるのだ")

    def refresh_depots(self, force_=False):
        if force_ or time.time() - self.depots_at > 30:
            self.depots = depot_sites(self.game)
            self.depots_at = time.time()
        return self.depots

    def post(self, pid):
        return next((p for p in self.state["posts"] if p["id"] == pid), None)

    def counts(self):
        c = {}
        for f in self.state["fighters"].values():
            if f["post"]:
                c[f["post"]] = c.get(f["post"], 0) + 1
        return c

    # -- one pass
    def step(self):
        s, now = self.state, time.time()
        if not s["posts"] or now - s.get("planned", 0) > REPLAN:
            self.replan()
        o = self.game.observe()
        rows = o["rows"]
        self.alive = set(o.get("names") or [])
        # UPS between two passes at least 15 s apart.
        u = self.ups
        if u["tick"] is None or o["tick"] < u["tick"]:
            u.update(tick=o["tick"], at=now)
        elif now - u["at"] >= 15:
            u.update(rate=(o["tick"] - u["tick"]) / (now - u["at"]), tick=o["tick"], at=now)
        if s.get("tick") and o["tick"] < s["tick"] - 600:
            log(f"the game went back {s['tick'] - o['tick']} ticks (an older save): fighters that are gone are enlisted again, not counted as lost")
            s["reset"] = True
        s["tick"] = o["tick"]
        if "kills0" not in s or o["kills"] < s["kills0"]:
            s["kills0"] = o["kills"]
        if o["kills"] - s["kills0"] != s.get("kills", 0):
            log(f"kills: +{o['kills'] - s['kills0'] - s.get('kills', 0)} (total {o['kills'] - s['kills0']} since the garrison started; turrets included)")
        s["kills"] = o["kills"] - s["kills0"]
        self.muster(rows, now)
        self.focus(now)
        self.tend(rows, now)
        self.sortie(rows, now)
        self.fallen(now)
        self.grow(rows, o, now)
        self.summary(rows, o, now)
        save(s)

    def muster(self, rows, now):
        """Who is gone. Whether a fighter died is decided in fallen(), from the director's log."""
        s = self.state
        gone = [n for n, f in s["fighters"].items() if n not in rows and f.get("seen")]
        seen = sum(1 for f in s["fighters"].values() if f.get("seen"))
        reset = s.pop("reset", False) or (len(gone) > 10 and len(gone) > 0.6 * seen)
        if reset and gone:
            log(f"{len(gone)} of {seen} fighters are gone at once: a restart, not a battle; enlisting them again")
        for name in gone:
            f = s["fighters"].pop(name)
            if not reset:
                s.setdefault("missing", {})[name] = dict(f, since=now)
        for name in [n for n, f in s["fighters"].items() if n not in rows and not f.get("seen") and now - f["born"] > 60]:
            del s["fighters"][name]  # never appeared (the spawn failed)

    def fallen(self, now):
        """A missing fighter died when the sentinel reported a worker's death where it was last
        seen; otherwise somebody sent it home. The dead are counted at their post; a post that
        keeps losing fighters is doubled."""
        s = self.state
        self.deaths = [d for d in self.deaths if now - d[0] < 120]
        for name, f in list(s.get("missing", {}).items()):
            at = f.get("at") or [0, 0]
            death = next((d for d in self.deaths if math.dist(d[1:], at) <= 3 * REACH), None)
            if not death:
                if now - f["since"] > 25:
                    del s["missing"][name]
                    log(f"{name} left (state {f['state']}, last seen {at}): sent home, not killed")
                continue
            self.deaths.remove(death)
            del s["missing"][name]
            s["lost"] += 1
            post = self.post(f["post"])
            log(f"lost {name} at {'post ' + f['post'] if post else 'no post'} (state {f['state']}, died at {death[1]},{death[2]})")
            if not post:
                continue
            post["lost"] = post.get("lost", 0) + 1
            post.setdefault("lost_at", []).append(now)
            if post.get("reserve"):
                post["size"] = max(post["size"], reserve_size(s["posts"], post["id"], self.counts()))
            if doubled(post, now):
                log(f"DOUBLED post {post['id']} to {post['size']}: {LOSSES} fighters lost there within {LOSS_WINDOW // 60} min")
                say(f"守備隊がやられたから、その持ち場を{post['size']}人に倍増するのだ")

    def tend(self, rows, now):
        s = self.state
        k = s["kit"]
        low = low_mark(k["mags"])
        busy = {}
        for f in s["fighters"].values():
            if f["state"] == "resupply":
                busy[f["post"]] = busy.get(f["post"], 0) + 1
        counts = self.counts()
        drop = []
        for name, f in s["fighters"].items():
            r = rows.get(name)
            if not r:
                continue
            f["seen"], f["at"], f["mags"] = True, [r["x"], r["y"]], r["mags"]
            post = self.post(f["post"])
            if not post:
                continue  # grow() gives it a post
            here = math.dist((r["x"], r["y"]), (post["x"], post["y"]))
            idle = not r["doing"] and not r["queued"]
            if r["error"]:
                f["errors"] = f.get("errors", 0) + 1
                key = (name, r["error"])
                if f["errors"] <= 3 or f["errors"] % 20 == 0:
                    log(f"{name} ({f['state']}): {r['error']} (x{f['errors']})")
                if f["state"] == "kit" and not r["gun"] and "not enough" in r["error"] and f.get("rekit", 0) < 3:
                    # The chest was emptied by someone else since the last count: another chest.
                    self.depots_at = 0
                    f["rekit"] = f.get("rekit", 0) + 1
                    if self.equip(name, f, post, rows):
                        continue
                if f["state"] == "kit" and not r["gun"]:
                    # A recruit that cannot get its kit goes home (the director takes home whoever
                    # is idle and off the roster); a chest whose stand cannot be reached rests.
                    if r["error"].startswith("walk") and f.get("chest"):
                        self.bad[tuple(f["chest"])] = now + 600
                    if "not enough" in r["error"]:
                        self.depots_at = 0
                    drop.append(name)
                elif f["state"] == "resupply" and ("not enough" in r["error"] or "too far" in r["error"] or "no entity" in r["error"]):
                    self.resupply(name, f, post, r, skip=f.get("chest"))
                else:
                    if f["errors"] >= 6 and not post.get("reserve") and REACH < here < LEG and f["state"] in ("kit", "march"):
                        post["bad"] = True
                        log(f"post {post['id']} cannot be reached ({r['error']}): given up, its fighters go elsewhere")
                        f["post"] = None
                        continue
                    self.game.order(name, march(post, None if f["errors"] > 1 else spot_of(post, f.get("slot", 0)),
                                                radius=min(12, 3 + 3 * f["errors"]), start=(r["x"], r["y"])))
                    f["state"] = "march"
                continue
            if f.pop("moved", None):
                self.game.order(name, march(post, spot_of(post, f.get("slot", 0)), start=(r["x"], r["y"])))
                f["state"] = "march"
                continue
            if r["doing"] == "wait" and r["gun"]:
                if here <= REACH - 2:
                    if f["state"] != "hold":
                        f["state"], f["errors"] = "hold", 0
                elif f["state"] in ("hold", "march", "kit") and not self.sorties.get(post["id"], {}).get("until", 0) > now:
                    self.game.order(name, march(post, spot_of(post, f.get("slot", 0)), start=(r["x"], r["y"])))  # drifted (fled without ammunition, a sortie)
                    f["state"] = "march"
                    continue
                if r["queued"] < 3:
                    self.game.order(name, [HOLD] * HOLDS, replace=False)
            elif idle:
                if f["state"] == "kit" and not r["gun"] and now - f["born"] < 20:
                    continue   # just spawned
                if r["gun"] or r["mags"]:
                    self.game.order(name, [{"type": "arm"}] + march(post, spot_of(post, f.get("slot", 0)), start=(r["x"], r["y"])))
                    f["state"] = "march"
                else:
                    drop.append(name)
                continue
            if f["state"] == "hold" and r["mags"] < low and busy.get(post["id"], 0) < max(1, counts.get(post["id"], 1) // 3):
                busy[post["id"]] = busy.get(post["id"], 0) + 1
                self.resupply(name, f, post, r)
        self.discharge(drop)

    def discharge(self, names):
        s = self.state
        for name in names:
            s["fighters"].pop(name, None)
            s.setdefault("retired", []).append(name)   # it still walks home under this name
            self.game.rcon.lua(f'local w = storage.claude.crew.workers["{name}"] if w then w.garrison = nil end')
            s["tokens"] = s.get("tokens", 0) + s["kit"]["iron"]
            for item in ("iron", "copper", "steel"):
                s["spent"][item] -= s["kit"][item]
            log(f"{name} could not get its kit: discharged (it hands in what it carries and leaves)")

    def resupply(self, name, f, post, r, skip=None):
        """The fighter walks to the nearest iron chest, makes its magazines and comes back; the
        rest of the squad holds. Never held back by the budget."""
        s = self.state
        k = s["kit"]
        n = max(4, k["mags"] - r["mags"])
        per = 8 if k["ammo"] == "piercing-rounds-magazine" else 4
        chests = [c for c in self.refresh_depots()["iron"] if c["n"] >= per * n + 20 and c["chest"] != skip]
        if not chests:
            self.note("no-iron", "no depot chest holds iron for magazines: fighters cannot resupply")
            return
        c = min(chests, key=lambda c: math.dist(c["chest"], (r["x"], r["y"])))
        c["n"] -= per * n
        ammo = k["ammo"] if k["ammo"] == "firearm-magazine" else "firearm-magazine"  # steel is not carried to the posts
        cmds = march({"x": c["stand"][0], "y": c["stand"][1]}, radius=2, start=(r["x"], r["y"]))[:-HOLDS - 1]
        cmds.append({"type": "take", "x": c["chest"][0], "y": c["chest"][1], "item": "iron-plate", "count": 4 * n, "need": True})
        cmds += ammo_crafts(ammo, n) + [{"type": "arm"}] + march(post, spot_of(post, f.get("slot", 0)), start=c["stand"])
        self.game.order(name, cmds)
        f["state"], f["chest"] = "resupply", c["chest"]
        s["spent"]["iron"] += 4 * n
        s["tokens"] = s.get("tokens", 0) - 4 * n
        log(f"{name} at post {post['id']} is down to {r['mags']} magazines: to the chest at {c['chest'][0]:.0f},{c['chest'][1]:.0f} for {n} more")

    def site_for(self, post, k):
        now = time.time()
        return pick_site(self.refresh_depots(), k, post, {c for c, until in self.bad.items() if until > now})

    def equip(self, name, f, post, rows, retry=False):
        k = self.state["kit"]
        site = self.site_for(post, k)
        if not site:
            return False
        site["iron"]["n"] -= k["iron"]
        site["copper"]["n"] -= k["copper"]
        self.game.order(name, kit_orders(site, k, post, spot_of(post, f.get("slot", 0))))
        f["state"] = "kit"
        return True

    def sortie(self, rows, now):
        """New lines of the director's log: the ring's reserve goes where the enemy is and returns."""
        try:
            size = DIRECTOR_LOG.stat().st_size
        except OSError:
            return
        if self.log_at is None or size < self.log_at:
            self.log_at = size
            return
        with DIRECTOR_LOG.open("rb") as fh:
            fh.seek(self.log_at)
            text = fh.read(400_000).decode("utf-8", "replace")
        self.log_at += len(text.encode("utf-8"))
        s = self.state
        line = [p for p in s["posts"] if not p.get("reserve") and p.get("res")]
        near = s.get("info", {}).get("near", 4 * REACH)
        targets = {}
        counts = self.counts()
        allposts = [p for p in s["posts"] if not p.get("reserve")]
        for e in parse_lines(text.splitlines()):
            if e["kind"] == "died":
                self.deaths.append([now, e["x"], e["y"]])
            if e["kind"] == "lost" and allposts and now - self.hit_at > REPLAN_HIT:
                p = nearest(allposts, (e["x"], e["y"]))
                if math.dist((p["x"], p["y"]), (e["x"], e["y"])) > 2 * REACH or not counts.get(p["id"]):
                    self.hit_at, s["planned"] = now, 0
                    log(f"lost {e['n']} at {e['x']},{e['y']} where no fighter stands: the posts are drawn again now")
            if e["kind"] not in ("hit", "lost", "near") or not line:
                continue
            post = nearest(line, (e["x"], e["y"]))
            d = math.dist((post["x"], post["y"]), (e["x"], e["y"]))
            if (e["kind"] == "near" and (d > near or e["n"] < 3)) or d > max(near, HOT_SHARE * s.get("info", {}).get("extent", 0)):
                continue
            w = e["n"] * (10 if e["kind"] != "near" else 1)
            if w >= targets.get(post["res"], (0,))[0]:
                # Stand at the post that is threatened, not out among the nests.
                targets[post["res"]] = (w, post if d > REACH else {"x": e["x"], "y": e["y"]}, e)
        for rid, (_, at, e) in targets.items():
            res = self.post(rid)
            if not res:
                continue
            last = self.sorties.get(res["id"], {})
            if now - last.get("at", 0) < SORTIE_EVERY:
                continue
            men = [n for n, f in s["fighters"].items() if f["post"] == res["id"] and f["state"] in ("hold", "sortie") and n in rows and rows[n]["gun"]]
            if not men:
                continue
            for name in men:
                self.game.order(name, [{"type": "walk", "x": at["x"], "y": at["y"], "radius": 6}, {"type": "wait", "ticks": 1500}]
                                + march(res))
                s["fighters"][name]["state"] = "sortie"
            self.sorties[res["id"]] = {"at": now, "until": now + 120}
            log(f"reserve {rid} ({len(men)}) to {at['x']:.0f},{at['y']:.0f}: {e['kind']} {e['n']} at {e['x']},{e['y']}")

    def note(self, key, text, every=300):
        if time.time() - self.noted.get(key, 0) > every:
            self.noted[key] = time.time()
            log(text)

    def grow(self, rows, o, now):
        s = self.state
        k = s["kit"]
        depots = self.refresh_depots()
        inc, fl = income(), floor()
        # Above SHARE only for the squads where the losses are (entrances under attack, a focus);
        # the rest of the outline fills at SHARE so the builders can rebuild the turret rings.
        have = self.counts()
        hot = sum(max(0, p["size"] - have.get(p["id"], 0)) for p in s["posts"] if p.get("strong") and not p.get("bad"))
        s["share"] = share_for(inc, 0, min(GOAL, math.ceil(hot / (1 - RESERVE))), k["iron"])
        s["floor"] = fl
        s["tokens"] = budget_step(s.get("tokens", 0.0), inc, depots["iron_total"],
                                  min(60, now - s.get("budget_at", now)), s["share"], fl)
        s["budget_at"] = now
        counts = self.counts()
        want = wanted(s["posts"], counts, limit=BATCH + 40)
        # Fighters whose post is gone take the first open places.
        for name, f in s["fighters"].items():
            if f["post"] is None and want and name in rows:
                pid = want.pop(0)
                f["post"], f["slot"] = pid, counts.get(pid, 0)
                counts[pid] = counts.get(pid, 0) + 1
                self.game.order(name, [{"type": "arm"}] + march(self.post(pid), spot_of(self.post(pid), f["slot"]), start=(rows[name]["x"], rows[name]["y"])))
                f["state"] = "march"
        if not want:
            return
        if self.ups["rate"] < UPS_MIN:
            return self.note("ups", f"server at {self.ups['rate']:.1f} UPS: no new fighters until it is back above {UPS_MIN:.0f}", 120)
        kitting = sum(1 for f in s["fighters"].values() if f["state"] == "kit")
        room = min(BATCH, KITTING_MAX - kitting, int(s["tokens"] // k["iron"]))
        if room <= 0:
            if s["tokens"] < k["iron"]:
                self.note("budget", f"budget: {s['tokens']:.0f} iron left of the {s['share']:.0%} share (income {inc:.0f}/min, "
                                    f"depots {depots['iron_total']} over a floor of {fl:.0f}); {len(s['fighters'])} fighters out, more as the share refills")
            return
        free = names(room, other_names() | set(s["fighters"]) | set(s.get("retired", [])) | self.alive)
        if not free:
            return self.note("names", "no free names left: add syllables to garrison.A / garrison.B")
        made = 0
        for name, pid in zip(free, want):
            post = self.post(pid)
            site = self.site_for(post, k)
            if not site:
                self.note("stock", f"no chest holds {k['iron'] + CHEST_FLOOR} iron (or no copper): waiting for the depots")
                break
            slot = counts.get(pid, 0)
            got = self.game.enlist(name, site["copper"]["stand"][0], site["copper"]["stand"][1], kit_orders(site, k, post, spot_of(post, slot)))
            if got != "ok":
                s.setdefault("retired", []).append(name)
                log(f"{name} could not be enlisted ({got}); the name is skipped")
                continue
            counts[pid] = slot + 1
            site["iron"]["n"] -= k["iron"]
            site["copper"]["n"] -= k["copper"]
            s["fighters"][name] = {"post": pid, "slot": slot, "state": "kit", "born": now, "chest": site["iron"]["chest"]}
            s["tokens"] -= k["iron"]
            for item in ("iron", "copper", "steel"):
                s["spent"][item] += k[item]
            s["enlisted"] += 1
            made += 1
        if made:
            posts = sorted({s["fighters"][n]["post"] for n in free[:made] if n in s["fighters"]})
            log(f"enlisted {made} (total {len(s['fighters'])}) for posts {', '.join(posts[:6])}; budget {s['tokens']:.0f} iron, UPS {self.ups['rate']:.1f}")

    def summary(self, rows, o, now):
        s = self.state
        low = low_mark(s["kit"]["mags"])
        per = {}
        for name, f in s["fighters"].items():
            if f["post"]:
                per.setdefault(f["post"], []).append(f)
        dry = [pid for pid, fs in per.items() if any(f["state"] == "hold" for f in fs)
               and all(f.get("mags", 99) == 0 for f in fs if f["state"] == "hold")]
        s["summary"] = {"time": now, "fighters": len(s["fighters"]), "holding": sum(1 for f in s["fighters"].values() if f["state"] == "hold"),
                        "posts_manned": sum(1 for pid in per if not pid.startswith("r")), "open_points": s.get("info", {}).get("open"), "posts": sum(1 for p in s["posts"] if not p.get("reserve")),
                        "force": force(s["posts"]), "low": sum(1 for f in s["fighters"].values() if f.get("mags", 99) < low and f["state"] == "hold"),
                        "dry_posts": dry, "kills": s.get("kills", 0), "lost": s["lost"], "ups": round(self.ups["rate"], 1),
                        "iron": s["spent"]["iron"], "evo": o["evo"], "workers": o["workers"]}
        for pid in dry:
            self.note("dry" + pid, f"post {pid} has NO ammunition", 120)

    def run(self):
        s = self.state
        log(f"garrison supervisor up (pid {os.getpid()}); {len(s['fighters'])} fighters in the state file")
        if not s.get("announced"):
            say("砲塔が足りないところに、銃を持った守備隊を並べるのだ")
            s["announced"] = True
        while True:
            try:
                self.step()
            except KeyboardInterrupt:
                raise
            except Exception as error:  # the server restarts, RCON drops: try again
                self.note("error" + type(error).__name__, f"error: {error!r}; trying again", 30)
                time.sleep(10)
            time.sleep(PASS)


# --- commands --------------------------------------------------------------------------------------------

def running():
    pid = load().get("pid")
    if not pid:
        return None
    try:
        os.kill(pid, 0)
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return pid if b"garrison" in f.read() else None
    except OSError:
        return None


def start(n):
    if running():
        print(f"already running (pid {running()})")
        return
    arg = f" {n}" if n else ""
    cmd = f"cd {ROOT} && bin/garrison run{arg}"
    done = subprocess.run(["tmux", "new-window", "-d", "-t", "factorio", "-n", "garrison", cmd], capture_output=True, text=True)
    if done.returncode:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a") as out:
            subprocess.Popen([str(ROOT / "bin" / "garrison"), "run"] + ([str(n)] if n else []), cwd=ROOT, stdout=out,
                             stderr=out, stdin=subprocess.DEVNULL, start_new_session=True)
        print("no tmux session: started detached")
    else:
        print("started in tmux window factorio:garrison")


def measure_ups(game, seconds=20):
    t0, a = time.time(), int(game.rcon.lua("rcon.print(game.tick)").strip())
    time.sleep(seconds)
    b = int(game.rcon.lua("rcon.print(game.tick)").strip())
    return (b - a) / (time.time() - t0)


def status(quick=False):
    s = load()
    if not s.get("posts"):
        print("garrison: never started (bin/garrison start)")
        return
    game = Game()
    rows = game.observe()["rows"]
    k = s["kit"]
    low = low_mark(k["mags"])
    pid = running()
    fs = s["fighters"]
    states = {}
    for f in fs.values():
        states[f["state"]] = states.get(f["state"], 0) + 1
    print(f"GARRISON  supervisor {'pid %d' % pid if pid else 'NOT RUNNING'}, state saved {time.time() - s.get('saved', 0):.0f} s ago")
    print(f"fighters  {len(fs)} of {force(s['posts'])} wanted ({', '.join(f'{v} {k_}' for k_, v in sorted(states.items()))}); "
          f"alive in the game {len(rows)}; enlisted {s['enlisted']}, lost {s['lost']}")
    print(f"kills     {s.get('kills', 0)} since the start (force statistics: turrets included)")
    mags = [rows[n]["mags"] for n in fs if n in rows and fs[n]["state"] in ("hold", "sortie")]
    if mags:
        print(f"ammo      {k['ammo']}: {sum(mags)} magazines on {len(mags)} fighters in place, least {min(mags)}, "
              f"{sum(1 for m in mags if m < low)} under {low} (resupply), {sum(1 for m in mags if m == 0)} empty")
    print(f"cost      {s['spent']['iron']} iron, {s['spent']['copper']} copper, {s['spent']['steel']} steel; "
          f"budget left {s.get('tokens', 0):.0f} iron ({s['share']:.0%} of income {income():.0f}/min; depots keep {s.get('floor', floor()):.0f} for the builders)")
    for ring in sorted({p["ring"] for p in s["posts"]}):
        mine = [p for p in s["posts"] if p["ring"] == ring]
        at = mine[0].get("ring_at", ["?", "?"]) if ring >= 0 else ["links", ""]
        cnt = {p["id"]: [n for n, f in fs.items() if f["post"] == p["id"]] for p in mine}
        n = sum(len(v) for v in cnt.values())
        if not n:
            print(f"ring {ring} ({at[0]},{at[1]}): 0 of {sum(p['size'] for p in mine)} fighters, {sum(1 for p in mine if not p.get("reserve"))} posts")
            continue
        print(f"ring {ring} ({at[0]},{at[1]}): {n} fighters, {sum(1 for p in mine if cnt[p['id']] and not p.get('reserve'))} of {sum(1 for p in mine if not p.get("reserve"))} posts manned")
        for p in mine:
            men = cnt[p["id"]]
            if not men and not p.get("lost"):
                continue
            there = sum(1 for m in men if fs[m]["state"] == "hold")
            least = min((rows[m]["mags"] for m in men if m in rows and fs[m]["state"] == "hold"), default=0)
            tag = "reserve" if p.get("reserve") else "STRONG" if p.get("strong") else "post"
            size = p["size"] if not p.get("reserve") else max(p["size"], reserve_size(s["posts"], p["id"], {q["id"]: sum(1 for f in fs.values() if f["post"] == q["id"]) for q in s["posts"]}))
            print(f"  {tag:7} {p['id']:14} {len(men):3}/{size:<3} in place {there:3}  least ammo {least:3}  lost {p.get('lost', 0)}"
                  + (f"  doubled x{p['doubled']}" if p.get("doubled") else "") + ("  UNREACHABLE" if p.get("bad") else ""))
    if not quick:
        ups = measure_ups(game)
        print(f"UPS       {ups:.1f} over 20 s ({'growing' if ups >= UPS_MIN else 'NOT growing: under %.0f' % UPS_MIN}); crew workers in the game: {s.get('summary', {}).get('workers', '?')}")


def stop():
    pid = running()
    if pid:
        os.kill(pid, 15)
        time.sleep(1)
    s = load()
    game = Game()
    rows = game.observe()["rows"]
    print(f"disarmed {game.disarm()} fighters")
    depots = json.loads(DEPOTS.read_text(encoding="utf-8"))
    chests = sorted((d for d in depots if d.get("returns") or "item" not in d), key=lambda d: not d.get("returns"))
    for name in rows:
        cmds, at = [], None
        for d in chests:
            if d["stand"] != at:
                at = d["stand"]
                cmds.append({"type": "walk", "x": at[0], "y": at[1], "radius": 1})
            cmds.append({"type": "store", "x": d["chest"][0], "y": d["chest"][1], "skip": True})
        game.order(name, cmds + [{"type": "leave"}])
    s["fighters"], s["pid"] = {}, None
    save(s)
    log(f"stop: {len(rows)} fighters store their items and leave (the director takes home whoever finds the chests full)")


def main():
    args = sys.argv[1:]
    cmd = args[0] if args else ""
    n = int(args[1]) if len(args) > 1 and args[1].isdigit() else 0
    if cmd == "plan":
        print(describe(draft(n, Game()), n))
    elif cmd == "start":
        start(n)
    elif cmd == "run":
        Supervisor(n).run()
    elif cmd == "status":
        status("--quick" in args)
    elif cmd == "focus":
        if len(args) > 1 and args[1] == "off":
            FOCUS.unlink(missing_ok=True)
            print("focus off")
            return
        x, y, size = float(args[1]), float(args[2]), int(args[3])
        minutes = float(args[4]) if len(args) > 4 else 60
        write_atomic(FOCUS, json.dumps({"x": x, "y": y, "size": size, "at": time.time(), "until": time.time() + 60 * minutes}) + "\n")
        print(f"focus: {size} fighters at {x:.0f},{y:.0f} for {minutes:.0f} min (the supervisor acts on its next pass)")
    elif cmd == "stop":
        stop()
    else:
        sys.exit(__doc__)
