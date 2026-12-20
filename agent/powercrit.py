"""Power-critical plans: every plan that fuels or wires the boilers that make the base's power.

On 2026-12-20 (16:00-16:27) the home coal patch ran dry and the base's coal came from the
north-west outpost alone. Three small poles of coal-nw-mine were lost, a 24-pole island with 12
coal drills went dark, less coal made less power: 5 MW of 54 MW used, 370 machines browned out.
Nothing knew that coal-nw-mine was what the boilers hung on: the casualty breaker barred it and
the scheduler's builder split gave it no builder although it headed the queue.

What counts is found from the plans, not from a hand list (no RCON, plan files only):
  - fuel: every inserter that drops into a boiler; what it picks from (a belt, or another boiler
    in a chain); the belts upstream of that, through undergrounds and splitters, across plans;
    the mining drills that drop onto those belts (on coal where the map says so);
  - wires: every electric consumer of that chain (drills, electric inserters) and the poles
    from a pole that covers it to a pole that covers a steam engine, by the fewest missing
    poles, then the fewest hops (wire reach of the two poles).
A plan that owns any such entity is power-critical; `missing` names the critical entities
that do not stand (the broken links).

  bin/powercrit                the critical plans, their roles, what is missing
  bin/powercrit chains         which plans each group of boilers hangs on
  bin/powercrit guard [--save] bastions between the nests within 200 tiles and the power-critical
                               sites (agent/defense3.py); --save writes plans/bastion-pc-N.json
"""
import heapq
import json
import math
import sys
import time
from collections import defaultdict

from .paths import ROOT, RUNTIME, write_atomic

PLANS = ROOT / "plans"
STATE = RUNTIME / "power-critical.json"

VEC = {"north": (0, -1), "east": (1, 0), "south": (0, 1), "west": (-1, 0)}
INSERTERS = {"burner-inserter": 1, "inserter": 1, "fast-inserter": 1, "bulk-inserter": 1,
             "stack-inserter": 1, "long-handed-inserter": 2}
UG_REACH = {"underground-belt": 6, "fast-underground-belt": 8, "express-underground-belt": 10}
POLES = {"small-electric-pole": (2.5, 7.5), "medium-electric-pole": (3.5, 9.0),
         "big-electric-pole": (1.0, 30.0), "substation": (9.0, 18.0)}   # (supply half-width, wire reach)
DRILLS = {"electric-mining-drill": 3, "burner-mining-drill": 2}
SIZE = {"boiler": (3, 2), "steam-engine": (3, 5), "electric-mining-drill": (3, 3), "burner-mining-drill": (2, 2)}
GENERATORS = ("steam-engine", "steam-turbine")
MISSING_COST = 1000   # a missing pole on the way costs this many standing ones
MAX_NODES = 200000    # the upstream walk stops here (a loop through the whole bus)

cache = {}


def is_belt(item):
    return item.endswith("transport-belt") or item.endswith("underground-belt") or item.endswith("splitter")


def tile(x, y):
    return (math.floor(x), math.floor(y))


def footprint(e):
    """Tiles an entity covers (boilers, engines and drills by size and direction; splitters 2x1)."""
    item, x, y, d = e["item"], e["x"], e["y"], e.get("dir") or "north"
    if item.endswith("splitter"):
        if d in ("north", "south"):
            return [tile(x - 0.5, y), tile(x + 0.5, y)]
        return [tile(x, y - 0.5), tile(x, y + 0.5)]
    w, h = SIZE.get(item, (1, 1))
    if d in ("east", "west"):
        w, h = h, w
    x0, y0 = x - w / 2, y - h / 2
    return [(math.floor(x0 + i + 0.5), math.floor(y0 + j + 0.5)) for i in range(w) for j in range(h)]


def load(folder=None):
    """{plan: [entities]} of every plan file, cached by file time."""
    folder = folder or PLANS
    got = cache.setdefault("plans", {})
    out = {}
    for path in sorted(folder.glob("*.json")):
        try:
            stamp = path.stat().st_mtime
        except OSError:
            continue
        old = got.get(path)
        if not old or old[0] != stamp:
            try:
                ents = json.loads(path.read_text(encoding="utf-8")).get("entities") or []
            except (OSError, ValueError, AttributeError):
                ents = old[1] if old else []
            got[path] = old = (stamp, ents)
        out[path.stem] = old[1]
    return out


DIR16 = {0: "north", 4: "east", 8: "south", 12: "west"}
BACK = {"north": "south", "south": "north", "east": "west", "west": "east"}
WORLD_TYPES = ("transport-belt", "underground-belt", "splitter", "inserter", "electric-pole", "boiler",
               "generator", "mining-drill")


def world_entities(con=None):
    """The game's own belts, poles, inserters, drills, boilers and engines (runtime/world.db, one
    read), in the plans' format: entities placed by hand or by an older generator link plans
    (coal-nw-export reaches the home boilers through belts no plan holds). An inserter's
    direction in the game points at its pickup; an underground's input or output is guessed by
    pairing along its line."""
    import sqlite3
    own = con is None
    if own:
        con = sqlite3.connect(f"file:{RUNTIME / 'world.db'}?mode=ro", uri=True, timeout=10)
    try:
        rows = con.execute("select name, type, x, y, dir from entity where force = 'player' and type in (%s)"
                           % ",".join("?" * len(WORLD_TYPES)), WORLD_TYPES).fetchall()
    finally:
        if own:
            con.close()
    out, ugs = [], defaultdict(list)
    for name, typ, x, y, d in rows:
        d = DIR16.get(d)
        if typ == "inserter":
            if d and name in INSERTERS:
                out.append({"item": name, "x": x, "y": y, "drop": BACK[d]})
            continue
        e = {"item": name, "x": x, "y": y, "dir": d or "north"}
        if typ == "underground-belt" and d:
            line = (name, d, x if d in ("north", "south") else y)
            ugs[line].append(e)
        out.append(e)
    for (name, d, _), ents in ugs.items():
        v = VEC[d]
        ents.sort(key=lambda e: e["x"] * v[0] + e["y"] * v[1])
        k = 0
        while k < len(ents):
            a = ents[k]
            b = ents[k + 1] if k + 1 < len(ents) else None
            if b and math.dist((a["x"], a["y"]), (b["x"], b["y"])) <= UG_REACH.get(name, 6):
                a["ug"], b["ug"] = "input", "output"
                k += 2
            else:
                a["ug"] = "output"
                k += 1
    return out


class Graph:
    """The entities of all plans, one node per (item, x, y) with the plans that own it; `extra`
    (the game's entities) adds the pieces no plan holds, owned by nobody."""

    def __init__(self, plans, extra=()):
        self.nodes, self.owners, at = [], [], {}
        for name, ents in list(plans.items()) + [(None, extra)]:
            for e in ents:
                try:
                    k = (e["item"], float(e["x"]), float(e["y"]))
                except (KeyError, TypeError, ValueError):
                    continue
                i = at.get(k)
                if i is None:
                    i = at[k] = len(self.nodes)
                    self.nodes.append(e)
                    self.owners.append(set())
                if name is not None:
                    self.owners[i].add(name)
        self.tiles = defaultdict(list)
        for i, e in enumerate(self.nodes):
            if is_belt(e["item"]) or e["item"] in SIZE or e["item"] in INSERTERS:
                for t in footprint(e):
                    self.tiles[t].append(i)
        self._belts()

    def at(self, t, test):
        return [i for i in self.tiles.get(t, ()) if test(self.nodes[i]["item"])]

    def _belts(self):
        """up[i]: the belt nodes and drills that move items into belt node i."""
        self.up = defaultdict(set)
        nodes = self.nodes
        for i, e in enumerate(nodes):
            item = e["item"]
            if is_belt(item):
                v = VEC.get(e.get("dir") or "north", (0, -1))
                if item.endswith("underground-belt") and e.get("ug") == "input":
                    reach = UG_REACH.get(item, 6)
                    x, y = tile(e["x"], e["y"])
                    for k in range(1, reach + 1):
                        hit = [j for j in self.tiles.get((x + v[0] * k, y + v[1] * k), ())
                               if nodes[j]["item"] == item and nodes[j].get("ug") == "output"
                               and nodes[j].get("dir") == e.get("dir")]
                        if hit:
                            self.up[hit[0]].add(i)
                            break
                    continue
                for t in footprint(e):
                    for j in self.tiles.get((t[0] + v[0], t[1] + v[1]), ()):
                        o = nodes[j]
                        if j == i or not is_belt(o["item"]):
                            continue
                        if o["item"].endswith("underground-belt") and o.get("ug") == "output":
                            continue   # nothing goes into the back of an underground's exit
                        if o["item"].endswith("splitter") and o.get("dir") != e.get("dir"):
                            continue   # a splitter takes from behind only
                        self.up[j].add(i)
            elif item in DRILLS:
                v = VEC.get(e.get("dir") or "north", (0, -1))
                half = DRILLS[item] / 2
                drop = tile(e["x"] + v[0] * (half + 0.5), e["y"] + v[1] * (half + 0.5))
                for j in self.at(drop, is_belt):
                    self.up[j].add(i)

    def feeders(self, boiler):
        """Inserters that drop into a boiler node: [(inserter, pickup tile)]."""
        out, seen = [], set()
        fp = set(footprint(self.nodes[boiler]))
        for t in fp:
            for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0), (0, -2), (2, 0), (0, 2), (-2, 0)):
                for i in self.at((t[0] + dx, t[1] + dy), lambda it: it in INSERTERS):
                    if i in seen:
                        continue
                    e = self.nodes[i]
                    v = VEC.get(e.get("drop") or "", None)
                    if not v:
                        continue
                    r = INSERTERS[e["item"]]
                    if tile(e["x"] + v[0] * r, e["y"] + v[1] * r) in fp:
                        seen.add(i)
                        out.append((i, tile(e["x"] - v[0] * r, e["y"] - v[1] * r)))
        return out


def coal_ok(ore_at):
    def ok(e):
        if ore_at is None or e["item"] not in DRILLS:
            return True
        try:
            got = ore_at(e["x"], e["y"])
        except Exception:
            return True
        return got is None or got == "coal"
    return ok


def fuel_chain(g, boiler, ore_at=None):
    """The node ids that bring fuel to one boiler: inserters, belts, drills, chained boilers."""
    ok = coal_ok(ore_at)
    chain, todo, boilers = set(), [], [boiler]
    seen_boilers = {boiler}
    while boilers:
        b = boilers.pop()
        for ins, pick in g.feeders(b):
            chain.add(ins)
            for j in g.tiles.get(pick, ()):
                item = g.nodes[j]["item"]
                if is_belt(item):
                    todo.append(j)
                elif item == "boiler" and j not in seen_boilers:
                    seen_boilers.add(j)
                    chain.add(j)
                    boilers.append(j)
    while todo and len(chain) < MAX_NODES:
        i = todo.pop()
        if i in chain:
            continue
        chain.add(i)
        for j in g.up.get(i, ()):
            if j in chain:
                continue
            if g.nodes[j]["item"] in DRILLS:
                if ok(g.nodes[j]):
                    chain.add(j)
            else:
                todo.append(j)
    return chain


def consumers(g, chain):
    return [i for i in chain if g.nodes[i]["item"] in ("electric-mining-drill",) or
            (g.nodes[i]["item"] in INSERTERS and g.nodes[i]["item"] != "burner-inserter")]


def covers(pole, e):
    """Does the pole's supply area touch the entity?"""
    half = POLES[pole["item"]][0]
    fp = footprint(e) if e["item"] in SIZE else [tile(e["x"], e["y"])]
    return any(abs(t[0] + 0.5 - pole["x"]) < half + 0.5 and abs(t[1] + 0.5 - pole["y"]) < half + 0.5 for t in fp)


class Poles:
    """The plans' pole graph and, for every pole, the cheapest way to a generator."""
    CELL = 32

    def __init__(self, g, stands):
        self.g = g
        self.ids = [i for i, e in enumerate(g.nodes) if e["item"] in POLES]
        self.grid = defaultdict(list)
        for i in self.ids:
            e = g.nodes[i]
            self.grid[(math.floor(e["x"] / self.CELL), math.floor(e["y"] / self.CELL))].append(i)
        self.stands = {i: bool(stands(g.nodes[i])) for i in self.ids}
        gens = [i for i, e in enumerate(g.nodes) if e["item"] in GENERATORS]
        sources = {p for gi in gens for p in self.near(g.nodes[gi], 9) if covers(g.nodes[p], g.nodes[gi])}
        self.cost, self.next = {}, {}
        heap = [(self._step(p), p) for p in sources]
        for c, p in heap:
            self.cost[p] = c
        heapq.heapify(heap)
        while heap:
            c, p = heapq.heappop(heap)
            if c > self.cost.get(p, math.inf):
                continue
            for q in self.wired(p):
                nc = c + self._step(q)
                if nc < self.cost.get(q, math.inf):
                    self.cost[q], self.next[q] = nc, p
                    heapq.heappush(heap, (nc, q))

    def _step(self, p):
        return 1 if self.stands[p] else MISSING_COST

    def near(self, e, r):
        cx, cy = math.floor(e["x"] / self.CELL), math.floor(e["y"] / self.CELL)
        k = math.ceil(r / self.CELL)
        for i in range(cx - k, cx + k + 1):
            for j in range(cy - k, cy + k + 1):
                yield from self.grid.get((i, j), ())

    def wired(self, p):
        a = self.g.nodes[p]
        ra = POLES[a["item"]][1]
        for q in self.near(a, ra):
            if q != p:
                b = self.g.nodes[q]
                if math.dist((a["x"], a["y"]), (b["x"], b["y"])) <= min(ra, POLES[b["item"]][1]):
                    yield q

    def way(self, e):
        """The poles from the cheapest pole that covers e to a generator, or None."""
        best = min((p for p in self.near(e, 10) if p in self.cost and covers(self.g.nodes[p], e)),
                   key=lambda p: self.cost[p], default=None)
        if best is None:
            return None
        out = [best]
        while out[-1] in self.next:
            out.append(self.next[out[-1]])
        return out


def analyse(plans=None, stands=None, ore_at=None, extra=(), status_at=None):
    """{"plans": {plan: {"roles": [...], "entities": n}}, "keys": {plan: [[item, x, y], ...]},
    "missing": {plan: [[item, x, y], ...]}, "chains": [{"boilers": n, "at": [x, y], "plans": [...],
    "missing": n}], "boilers": n}."""
    plans = load() if plans is None else plans
    stands = stands or (lambda e: True)
    g = Graph(plans, extra)
    real = set(map(id, extra))
    plain = stands
    stands = lambda e: id(e) in real or plain(e)   # an entity read from the game stands
    # Only boilers that stand make power: a planned plant is not yet what the base hangs on.
    boilers = [i for i, e in enumerate(g.nodes) if e["item"] == "boiler" and stands(e)]
    poles = Poles(g, stands)
    roles = defaultdict(set)
    crit = set()
    groups = {}
    unpowered = set()
    for b in boilers:
        chain = fuel_chain(g, b, ore_at)
        wires = set()
        for c in consumers(g, chain):
            way = poles.way(g.nodes[c])
            if way is None:
                unpowered.add(c)
            else:
                wires.update(way)
        nodes = chain | wires
        crit |= nodes
        for i in nodes:
            item = g.nodes[i]["item"]
            role = ("pole" if item in POLES else "fuel belt" if is_belt(item) else
                    "coal drill" if item in DRILLS else "boiler chain" if item == "boiler" else "fuel inserter")
            for o in g.owners[i]:
                roles[o].add(role)
        owners = frozenset(o for i in nodes for o in g.owners[i])
        grp = groups.setdefault(owners, {"boilers": 0, "at": [g.nodes[b]["x"], g.nodes[b]["y"]], "nodes": set(), "boiler_ids": []})
        grp["boilers"] += 1
        grp["boiler_ids"].append(b)
        grp["nodes"] |= nodes
    def bypassed(i):
        """A missing belt piece whose every tile holds a belt that stands (a splitter tap not yet
        spliced into coal-nw-export, 2026-12-20): the coal goes past, nothing is broken."""
        e = g.nodes[i]
        return is_belt(e["item"]) and all(any(j != i and id(g.nodes[j]) in real and is_belt(g.nodes[j]["item"])
                                               for j in g.tiles.get(t, ())) for t in footprint(e))

    gone_ids = {i for i in crit if not stands(g.nodes[i]) and not bypassed(i)}
    keys, missing = defaultdict(list), defaultdict(list)
    for i in crit:
        e = g.nodes[i]
        k = [e["item"], e["x"], e["y"]]
        gone = i in gone_ids
        for o in g.owners[i]:
            keys[o].append(k)
            if gone:
                missing[o].append(k)
    chains = []
    status_at = status_at or (lambda e: None)
    for owners, grp in groups.items():
        lost = [i for i in grp["nodes"] if i in gone_ids]
        dark, dry = defaultdict(int), defaultdict(int)
        for i in grp["nodes"]:
            e = g.nodes[i]
            if e["item"] not in DRILLS and e["item"] not in INSERTERS:
                continue
            st = status_at(e)
            who = ",".join(sorted(g.owners[i])) or "unplanned"
            if st == "no_power":
                dark[who] += 1
            elif st == "no_minable_resources" and e["item"] in DRILLS:
                dry[who] += 1
        drills = sum(1 for i in grp["nodes"] if g.nodes[i]["item"] in DRILLS)
        chains.append({"boilers": grp["boilers"], "at": grp["at"], "plans": sorted(owners), "missing": len(lost),
                       "broken": sorted({o for i in lost for o in g.owners[i]}),
                       "lost": [[g.nodes[i]["item"], g.nodes[i]["x"], g.nodes[i]["y"]] for i in lost[:5]],
                       "no_fuel": sum(1 for b in grp["boiler_ids"] if status_at(g.nodes[b]) == "no_fuel"),
                       "drills": drills, "dark": dict(dark), "dry": dict(dry)})
    chains.sort(key=lambda c: (-c["missing"], -c["boilers"]))
    share = {}
    for n in roles:
        ents = plans.get(n) or []
        share[n] = round(sum(1 for e in ents if stands(e)) / len(ents), 3) if ents else 1.0
    return {"plans": {n: {"roles": sorted(r), "entities": len(keys[n]), "share": share[n]} for n, r in roles.items()},
            "keys": dict(keys), "missing": dict(missing), "chains": chains, "boilers": len(boilers),
            "unpowered": len(unpowered)}


def compute(world=None, plans=None, ttl=60, save=None, attacked=()):
    """analyse() with the world's standing entities (schedule.World), cached for ttl seconds.
    plans: {name: entities} (default: every file in plans/). With a world read from
    runtime/world.db (it has .db) the game's own entities join the graph, and the result goes to
    runtime/power-critical.json and the brownout attention item (save, by default only then)."""
    now = time.time()
    plans = load() if plans is None else plans
    con = getattr(world, "db", None)
    save = con is not None if save is None else save
    sig = (tuple(sorted((n, len(e)) for n, e in plans.items())), getattr(world, "synced", None), save)
    got = cache.get("result")
    if got and got[0] == sig and now - got[1] < ttl:
        return got[2]
    stands = getattr(world, "stands", None)
    ore_at = getattr(world, "ore_under", None)
    try:
        extra = world_entities(con) if con is not None else []
    except Exception:
        extra = []
    status = getattr(world, "status", None)
    status_at = (lambda e: (status.get((round(e["x"] * 2), round(e["y"] * 2))) or ("", None))[1]) if status else None
    out = analyse(plans, stands, ore_at, extra, status_at)
    out["time"] = int(now)
    # Plans that stood once stay repairs when an attack takes more than a tenth of them
    # (coal-nw-mine fell to 87% when its trunk was cut, 2026-12-20 16:50).
    before = set(read(max_age=10 ** 9).get("stood") or []) if save else set(cache.get("stood") or [])
    # So do plans the sentinel saw lose entities (`attacked`, schedule.read_losses) that half stand.
    out["stood"] = sorted(before | {n for n, r in out["plans"].items() if r.get("share", 0) >= BUILT
                                    or (n in attacked and r.get("share", 0) >= 0.5)})
    cache["stood"] = out["stood"]
    try:
        out["alarm"] = alarm(out, world, note=save)
    except Exception as error:
        out["alarm"] = None
        out["alarm_error"] = repr(error)[:200]
    cache["result"] = (sig, now, out)
    if save:
        try:
            STATE.parent.mkdir(parents=True, exist_ok=True)
            slim = {k: v for k, v in out.items() if k != "keys"}
            write_atomic(STATE, json.dumps(slim, ensure_ascii=False) + "\n")
        except OSError:
            pass
    return out


LOW_USE = 0.5        # share: power used below this share of capacity ...
NO_FUEL = 0.2        # share: ... while this share of the standing boilers has no fuel is a brownout


def power_now(world, seconds=180):
    """(used kW, capacity kW) over the last minutes (runtime/world.db samples)."""
    return world.rate("power:used_kw", seconds), world.rate("power:capacity_kw", seconds)


def alarm(out, world, note=True):
    """The brownout alarm: power use far below capacity while boilers lack fuel. Names the broken
    link of the chain with the most boilers out (a missing critical entity, coal drills without
    power, a dry patch), writes the attention item (level alarm) or clears it. None when all is well."""
    from . import attention
    if world is None or not hasattr(world, "rate"):
        return None
    used, cap = power_now(world)
    chains = out.get("chains") or []
    boilers = sum(c["boilers"] for c in chains)
    cold = sum(c.get("no_fuel", 0) for c in chains)
    if not cap or not boilers or used >= LOW_USE * cap or cold < max(3, NO_FUEL * boilers):
        if note:
            attention.clear("director", "brownout")
        return None
    worst = max(chains, key=lambda c: (c.get("no_fuel", 0), c["boilers"]))
    links = []
    for c in sorted(chains, key=lambda c: -c.get("no_fuel", 0)):
        if not c.get("no_fuel"):
            continue
        if c["broken"]:
            links.append(f"{', '.join(c['broken'])} missing {c['missing']} critical entities ("
                         + ", ".join(f"{m[0]} {m[1]},{m[2]}" for m in c["lost"][:3]) + ")")
        for who, n in sorted(c.get("dark", {}).items(), key=lambda kv: -kv[1]):
            links.append(f"{n} coal drills/inserters of {who} report no power in world.db (a pole island: bin/doctor)")
        for who, n in sorted(c.get("dry", {}).items(), key=lambda kv: -kv[1]):
            if n >= 0.5 * max(1, c["drills"]):
                links.append(f"{n} of the {c['drills']} coal drills of {who} are dry (the patch is mined out)")
    links = list(dict.fromkeys(links))
    text = (f"BROWNOUT: {used / 1000:.1f} of {cap / 1000:.1f} MW used, {cold} of {boilers} boilers have no fuel; "
            + ("broken link: " + "; ".join(links[:3]) if links else "no missing entity found: the coal does not arrive (bin/doctor)"))
    fix = next((c["broken"][0] for c in sorted(chains, key=lambda c: -c.get("no_fuel", 0)) if c.get("no_fuel") and c["broken"]), None)
    command = "bin/powercrit chains; bin/doctor" + (f"; bin/build run plans/{fix}.json 1 --partial --detach" if fix else "")
    if note:
        attention.note("director", "brownout", text[:600], command, level="alarm")
    return {"text": text, "command": command, "used_kw": round(used), "capacity_kw": round(cap),
            "no_fuel": cold, "boilers": boilers, "fix": fix, "at": worst["at"]}


def read(max_age=1800):
    """The last runtime/power-critical.json (no plan or world reads): {} when older than max_age."""
    try:
        got = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return got if time.time() - got.get("time", 0) <= max_age else {}


def critical_names(max_age=1800):
    return set((read(max_age).get("plans") or {}))


BUILT = 0.9   # schedule.BUILT: a plan stands from this share on; below it, it is new work, not a repair


def repairs(out):
    """{plan: n critical entities missing} of the plans that stood (share >= BUILT): a lost link
    the boilers hung on. A plant still under construction (the north blocks) is scheduled as usual."""
    plans, stood = out.get("plans") or {}, set(out.get("stood") or [])
    return {n: len(v) for n, v in (out.get("missing") or {}).items()
            if v and (n in stood or (plans.get(n) or {}).get("share", 1.0) >= BUILT)}


def broken(max_age=1800):
    """repairs() of the last runtime/power-critical.json."""
    return repairs(read(max_age))


def watch(why, active, log=print, now=None):
    """The foreman's check after a pass: a power-critical plan with missing critical entities
    that is not being built is never starved silently. Logs (every 5 min a plan) and raises one
    attention item naming each such plan and why the pass did not send it."""
    from . import attention
    now = time.time() if now is None else now
    gone = broken()
    idle = {n: k for n, k in gone.items() if n not in active}
    if not idle:
        attention.clear("director", "power-critical")
        return {}
    told = cache.setdefault("told", {})
    out = {}
    for n, k in sorted(idle.items(), key=lambda kv: -kv[1]):
        w = why.get(n) or "not in the foreman's order (no builders from the scheduler, held or skipped)"
        out[n] = w
        if now - told.get(n, 0) >= 300:
            told[n] = now
            log(f"power-critical: {n} has {k} missing entities the boilers hang on and is not built: {w}"[:400])
    text = "power-critical plans not being built: " + "; ".join(f"{n} ({idle[n]} missing): {w}" for n, w in list(out.items())[:4])
    first = next(iter(out))
    attention.note("director", "power-critical", text[:600],
                   f"bin/powercrit; bin/schedule queue | head; bin/build run plans/{first}.json 1 --partial --detach",
                   level="error")
    return out


GUARD_R = 200        # tiles: nests this close to a power-critical site's polluters are what it is guarded from
GUARD_DEDUPE = 35    # tiles: a bastion this close to an existing bastion plan's centre is already there
POLLUTING = ("electric-mining-drill", "burner-mining-drill", "boiler")


def guard_nests(points, r=GUARD_R):
    """Nests within r of any point: runtime/threat-nests.json (within ~700 tiles of spawn, with the
    cloud's reach) and runtime/explore-danger.json (every nest the atlas or a scout has seen: the
    6-spawner nest at (-520,-599), 126 tiles from coal-nw-mine's drills, is only there)."""
    found = []
    for path in (RUNTIME / "threat-nests.json", RUNTIME / "explore-danger.json"):
        try:
            got = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rows = got.get("nests", []) if isinstance(got, dict) else got
        for n in rows if isinstance(rows, list) else []:
            if isinstance(n, dict) and "x" in n and (n.get("spawners") or 0) > 0:
                found.append(n)
    out = []
    for n in found:
        q = (float(n["x"]), float(n["y"]))
        if any(math.dist(q, (m["x"], m["y"])) < 24 for m in out):
            continue   # the same nest from both files
        if any(math.dist(q, p) <= r for p in points):
            out.append(n)
    return out


def guard(save=False, log=print):
    """Bastions for the power-critical sites (agent/defense3.py fronts and bastion_plan): every
    standing power-critical plan's drills and boilers are a site; every nest within GUARD_R of
    them gets a bastion between it and the site unless a bastion plan already stands there.
    Prints the bastions; save writes plans/bastion-pc-N.json (they still need a
    config/plan-graph.json entry to be queued). Returns the list."""
    from . import defense3
    out = read(max_age=10 ** 9)
    crit = [n for n, r in (out.get("plans") or {}).items() if r.get("share", 0) >= BUILT]
    plans = load()
    points = [(float(e["x"]), float(e["y"])) for n in crit for e in plans.get(n, []) if e.get("item") in POLLUTING]
    if not points:
        log("no power-critical site (run bin/powercrit first)")
        return []
    have = []
    for n, ents in plans.items():
        if n.startswith("bastion-"):
            ts = [(e["x"], e["y"]) for e in ents if e.get("item") == "gun-turret"]
            if ts:
                have.append((sum(t[0] for t in ts) / len(ts), sum(t[1] for t in ts) / len(ts)))
    db = defense3._db()
    try:
        nests = guard_nests(points)
        found = defense3.fronts(nests, points, ground=defense3.dry_ground(db))
    finally:
        db.close()
    new = [b for b in found if not any(math.dist((b["x"], b["y"]), h) < GUARD_DEDUPE for h in have)]
    k = 1 + max((int(n.rsplit("-", 1)[1]) for n in plans if n.startswith("bastion-pc-") and n.rsplit("-", 1)[1].isdigit()), default=0)
    for b in new:
        line = (f"bastion ({b['x']},{b['y']}) facing {b['facing']} for site {b['site']}, nests {b['nests']}"
                + ("  NO DRY GROUND" if b.get("no_ground") else ""))
        if save and not b.get("no_ground"):
            name = f"bastion-pc-{k}"
            p, at = defense3.bastion_plan(name, b)
            if p is None:
                line += f"  -> {name}: {at}"
            else:
                p.save()
                b["plan"] = name
                line += f"  -> plans/{name}.json at {at}, {len(p.entities)} entities"
                k += 1
        log(line)
    log(f"{len(nests)} nests within {GUARD_R} tiles of {len(points)} drills and boilers of {len(crit)} power-critical plans;"
        f" {len(found) - len(new)} bastions already planned there, {len(new)} new")
    return new


def main():
    args = sys.argv[1:]
    if args and args[0] == "guard":
        guard(save="--save" in args)
        return
    from .schedule import World, read_losses
    try:
        world = World()
    except Exception:
        world = None
    try:
        attacked = set(read_losses())
    except Exception:
        attacked = set()
    out = compute(world, ttl=0, attacked=attacked)
    if args and args[0] == "chains":
        for c in out["chains"]:
            print(f"{c['boilers']:3d} boilers at {c['at'][0]},{c['at'][1]}: {c['missing']} missing"
                  + (f" in {', '.join(c['broken'])}" if c["broken"] else "")
                  + (f"; {c['no_fuel']} without fuel" if c.get("no_fuel") else "")
                  + (f"; dark: {c['dark']}" if c.get("dark") else "") + (f"; dry: {c['dry']}" if c.get("dry") else "")
                  + f"; hang on {', '.join(c['plans'])}")
        if out.get("alarm"):
            print("ALARM " + out["alarm"]["text"])
        return
    print(f"{len(out['plans'])} power-critical plans for {out['boilers']} boilers"
          + (f"; {out['unpowered']} critical consumers no plan pole covers" if out["unpowered"] else ""))
    for n, r in sorted(out["plans"].items(), key=lambda kv: (-len(out["missing"].get(kv[0], [])), kv[0])):
        miss = out["missing"].get(n, [])
        print(f"  {n:32} {r['entities']:5d} critical  {', '.join(r['roles'])}"
              + (f"  MISSING {len(miss)}: " + ", ".join(f"{m[0]} {m[1]},{m[2]}" for m in miss[:3]) if miss else ""))


if __name__ == "__main__":
    main()
