"""Factory doctor: read the live game and say what is broken or limiting, worst first.

  bin/doctor               the report: problems (worst first), rows, power, flows, research, plans
  bin/doctor --all         do not shorten the lists
  bin/doctor --json        everything as JSON (for programs)
  bin/doctor row Y         one bus band (or the 10 rows around Y) in detail: every machine,
                           inserter and belt segment with its contents
  bin/doctor row Y X1 X2   the same, between two columns
  --no-save                do not update the history / state files (runtime/doctor-*.json)

Read-only on the game. The scan is lua/observe/doctor.lua, paged by 32-tile columns.
Severity: !!! production or safety is stopped, !! something is limiting or wrong, ! worth knowing.
"""
import json
import math
import sys
import time
from collections import Counter, defaultdict, deque

from . import rcon
from .paths import ROOT

LUA = ROOT / "lua" / "observe" / "doctor.lua"
PLANS = ROOT / "plans"
HISTORY = ROOT / "runtime" / "doctor-history.json"
STATE = ROOT / "runtime" / "doctor-state.json"
DEPOTS = ROOT / "config" / "depots.json"
PAGE = 1200  # entities per scan reply (about 130 bytes each)

DIRS = {0: (0, -1), 4: (1, 0), 8: (0, 1), 12: (-1, 0)}
DNAME = {0: "north", 4: "east", 8: "south", 12: "west"}
DNUM = {v: k for k, v in DNAME.items()}
BELTS = ("transport-belt", "underground-belt", "splitter")
STARVED = {"item_ingredient_shortage", "no_ingredients", "missing_science_packs", "no_fuel",
           "fluid_ingredient_shortage", "waiting_for_source_items"}
BLOCKED = {"full_output", "waiting_for_space_in_destination", "output_full"}
TARGETS = set(BELTS) | {"assembling-machine", "furnace", "lab", "container", "logistic-container", "boiler",
                         "ammo-turret", "rocket-silo", "mining-drill", "car", "cargo-wagon"}
FUELS = {"coal", "wood", "solid-fuel"}
KEY_ITEMS = ["iron-ore", "copper-ore", "coal", "stone", "iron-plate", "copper-plate", "steel-plate",
             "iron-gear-wheel", "copper-cable", "electronic-circuit", "inserter", "transport-belt",
             "automation-science-pack", "logistic-science-pack", "military-science-pack",
             "chemical-science-pack", "firearm-magazine"]
BUS_TOP, BUS_BAND = -41, 12  # agent/base.py: Bus(top=ROW_Y - 11), agent/layout.py: Bus.BAND


def num(v):
    return str(int(v)) if float(v).is_integer() else f"{v:g}"


def at(x, y=None):
    if y is None:
        x, y = x["x"], x["y"]
    return f"({num(x)},{num(y)})"


def lua_table(v):
    if isinstance(v, dict):
        return "{" + ", ".join(f"{k} = {lua_table(x)}" for k, x in v.items()) + "}"
    if isinstance(v, (list, tuple, set)):
        return "{" + ", ".join(lua_table(x) for x in v) + "}"
    if isinstance(v, str):
        return json.dumps(v)
    return repr(v)


def call(args, timeout=60):
    body = LUA.read_text(encoding="utf-8").split("\n", 1)[1]
    out = rcon.lua("local A = " + lua_table(args) + "\n" + body, timeout=timeout).strip()
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        raise SystemExit(f"doctor: unexpected reply from the game: {out[:400]}")


def as_dict(v):
    return v if isinstance(v, dict) else {}


NOT_OURS = ("character", "character-corpse", "corpse", "item-entity", "entity-ghost", "tile-ghost",
            "item-request-proxy", "car", "spider-vehicle", "combat-robot", "construction-robot", "logistic-robot")
NEST_NEAR, NEST_MAX = 120, 200   # spawners and worms this near our buildings are reported, at most this many


def standing_map():
    """Where our entities stand, from world.db (no game call): ({32-tile column: count}, box
    (x1, y1, x2, y2) or None, entity names, {(8-tile cell x, y)}, nests [(name, x, y)])."""
    from . import world
    marks = ",".join("?" * len(NOT_OURS))
    with world.reading() as con:
        rows = con.execute(f"select name, x, y from entity where force = 'player' and type not in ({marks})",
                           NOT_OURS).fetchall()
        nests = con.execute("select name, x, y from entity where force = 'enemy' "
                            "and type in ('unit-spawner', 'turret')").fetchall()
    columns, names, cells = Counter(), set(), set()
    for name, x, y in rows:
        columns[math.floor(x / 32)] += 1
        names.add(name)
        cells.add((math.floor(x / 8), math.floor(y / 8)))
    box = (min(r[1] for r in rows), min(r[2] for r in rows), max(r[1] for r in rows), max(r[2] for r in rows)) if rows else None
    return columns, box, names, cells, nests


def nests_near(cells, nests):
    """[[name, x, y, tiles to our nearest building cell, cell x, cell y]] of the nests within
    NEST_NEAR tiles of a cell of ours (the cell's centre), nearest first, NEST_MAX at most."""
    size = 128
    buckets = defaultdict(list)
    for cx, cy in cells:
        c = ((cx + 0.5) * 8, (cy + 0.5) * 8)
        buckets[(math.floor(c[0] / size), math.floor(c[1] / size))].append(c)
    out = []
    for name, x, y in nests:
        bx, by = math.floor(x / size), math.floor(y / size)
        near = [c for i in (-1, 0, 1) for j in (-1, 0, 1) for c in buckets.get((bx + i, by + j), ())]
        if not near:
            continue
        c = min(near, key=lambda c: (c[0] - x) ** 2 + (c[1] - y) ** 2)
        d = math.dist(c, (x, y))
        if d < NEST_NEAR:
            out.append([name, math.floor(x), math.floor(y), math.floor(d), c[0], c[1]])
    out.sort(key=lambda n: n[3])
    return out[:NEST_MAX]


def fetch(box=None):
    """The summary and every entity. `box` = (x1, x2, y1, y2) limits the scan.

    Every game call here is bounded: where our entities stand (the columns that page the scan,
    their box, the nests near them) comes from world.db, the summary call reads no entity, and
    the scan goes strip by strip (PAGE entities each). Until 2026-12-20 the summary counted every
    entity of the base box in one call: 15 s of a stopped server for each census (every 3 min)
    and each tie scan."""
    try:
        columns, base, names, cells, nests = standing_map()
    except Exception:
        columns, base, names, cells, nests = Counter(), None, set(), set(), []
    summary = call({"mode": "summary", "names": sorted(names)})
    summary["columns"] = {str(c): n for c, n in columns.items()}
    summary["box"] = list(base) if base else [1e9, 1e9, -1e9, -1e9]
    summary["enemy_units"] = []      # live units: bin/threat
    summary["enemy_nests"] = nests_near(cells, nests)
    summary["protos"] = as_dict(summary.get("protos"))
    summary["networks"] = []
    ents, recipes = [], {}
    if not base:
        return summary, ents, recipes
    bx1, by1, bx2, by2 = base
    lo_x, hi_x, lo_y, hi_y = int(bx1) - 34, int(bx2) + 34, int(by1) - 34, int(by2) + 34
    if box:
        strips = [(max(box[0], lo_x), min(box[1], hi_x))]
        lo_y, hi_y = max(box[2], lo_y), min(box[3], hi_y)
    else:
        cols = sorted(columns.items())
        strips, start, count = [], lo_x, 0
        for i, (c, n) in enumerate(cols):
            count += n
            if count >= PAGE and i < len(cols) - 1:
                strips.append((start, (c + 1) * 32))
                start, count = (c + 1) * 32, 0
        strips.append((start, hi_x))
    seen = []
    for x1, x2 in strips:
        if x1 >= x2 or lo_y >= hi_y:
            continue
        args = {"mode": "scan", "x1": x1, "x2": x2, "y1": lo_y, "y2": hi_y, "seen": seen}
        page = call(args)
        ents += page.get("e") or []
        recipes.update(as_dict(page.get("r")))
        for n in page.get("nets") or []:
            summary["networks"].append(n)
            seen.append(n["id"])
    unknown = sorted({e["n"] for e in ents} - set(summary["protos"]))
    if unknown:   # built since world.db was scanned
        summary["protos"].update(as_dict(call({"mode": "protos", "names": unknown}).get("protos")))
    return summary, ents, recipes


# --- the factory as a graph ----------------------------------------------------------------

class Factory:
    def __init__(self, summary, ents, recipes):
        self.summary, self.ents, self.recipes = summary, ents, recipes
        self.protos = as_dict(summary.get("protos"))
        self.by_u = {e["u"]: e for e in ents if e.get("u")}
        self.tile = {}
        for e in ents:
            for t in self.footprint(e["n"], e["x"], e["y"], e.get("d", 0)):
                self.tile[t] = e
        # An inserter that never moved reports no targets: take what stands on the tile.
        for e in ents:
            if e["t"] == "inserter" or e["t"] == "mining-drill":
                for key, pos in (("pt", e.get("pu")), ("dt", e.get("dp"))):
                    if pos and e.get(key) is None:
                        o = self.tile.get((int(pos[0] // 1), int(pos[1] // 1)))
                        if o and o.get("u") and o is not e and o["t"] in TARGETS:
                            e[key] = o["u"]
        self.belts = {e["u"]: e for e in ents if e["t"] in BELTS}
        self.out = {u: [o for o in e.get("o", []) if o in self.belts] for u, e in self.belts.items()}
        self.inp = defaultdict(list)
        for u, outs in self.out.items():
            for o in outs:
                self.inp[o].append(u)
        self.feeders = defaultdict(list)   # belt unit -> entities dropping onto it
        self.pickers = defaultdict(list)   # belt unit -> inserters taking from it
        self.givers = defaultdict(list)    # machine/chest unit -> inserters dropping into it
        self.takers = defaultdict(list)    # machine/chest unit -> inserters taking from it
        for e in ents:
            if e["t"] == "inserter":
                (self.feeders if e.get("dt") in self.belts else self.givers)[e.get("dt")].append(e)
                (self.pickers if e.get("pt") in self.belts else self.takers)[e.get("pt")].append(e)
            elif e["t"] == "mining-drill":
                (self.feeders if e.get("dt") in self.belts else self.givers)[e.get("dt")].append(e)
        self._label = {}
        self.rows, self.row_of = [], {}
        self.make_rows()

    def footprint(self, name, x, y, d=0):
        p = self.protos.get(name, {})
        w, h = p.get("w", 1), p.get("h", 1)
        if d in (4, 12) and w != h:
            w, h = h, w
        x0, y0 = round(x - w / 2), round(y - h / 2)
        return [(x0 + i, y0 + j) for i in range(w) for j in range(h)]

    def items_on(self, belt):
        c = Counter()
        for line in as_dict(belt.get("c")).values():
            c.update(line)
        return c

    # What an entity puts on a belt (or into a machine).
    def gives(self, e):
        if e["t"] == "mining-drill":
            return {e["ore"]} if e.get("ore") else set()
        src = self.by_u.get(e.get("pt"))
        if not src:
            return set()
        if src["t"] in ("assembling-machine", "furnace"):
            return set(self.recipes.get(src.get("recipe"), {}).get("prod", {}))
        if src["t"] == "container":
            return set(as_dict(src.get("inv")))
        if src["t"] in BELTS:
            return set(self.label(src["u"])[0]) | set(self.label(src["u"])[1])
        return set()

    def upstream(self, u, limit=4000):
        """Belts upstream of u, nearest first: [(unit, distance)]."""
        seen, order, q = {u}, [], deque([(u, 0)])
        while q and len(order) < limit:
            b, d = q.popleft()
            order.append((b, d))
            for i in self.inp.get(b, ()):
                if i not in seen:
                    seen.add(i)
                    q.append((i, d + 1))
        return order

    def downstream(self, u, limit=4000):
        seen, order, q = {u}, [], deque([(u, 0)])
        while q and len(order) < limit:
            b, d = q.popleft()
            order.append((b, d))
            for o in self.out.get(b, ()):
                if o not in seen:
                    seen.add(o)
                    q.append((o, d + 1))
        return order

    def label(self, u):
        """What a belt tile is meant to carry: (products of everything that feeds it upstream,
        items seen on it and upstream of it)."""
        if u not in self._label:
            self._label[u] = (set(), set())  # guards against inserter cycles
            made, seen = set(), set()
            for b, _ in self.upstream(u):
                seen.update(self.items_on(self.belts[b]))
                for f in self.feeders.get(b, ()):
                    made |= self.gives(f)
            self._label[u] = (made, seen)
        return self._label[u]

    # --- rows ---

    def make_rows(self):
        groups = defaultdict(list)
        for e in self.ents:
            t = e["t"]
            if t == "assembling-machine":
                key = ("assembler", e.get("recipe") or "no recipe", e["y"])
            elif t == "furnace":
                key = ("furnace", e.get("recipe") or "nothing yet", e["y"])
            elif t == "lab":
                key = ("lab", "research", e["y"])
            elif t == "mining-drill":
                dp = e.get("dp") or [e["x"], e["y"]]
                key = ("drill", e.get("ore") or "exhausted", round(dp[1] - 0.5) + 0.5)
            else:
                continue
            groups[key].append(e)
        for (kind, what, y), ms in groups.items():
            ms.sort(key=lambda e: e["x"])
            # machines of one recipe on one line, but far apart, are different rows
            part = [ms[0]]
            for m in ms[1:]:
                if m["x"] - part[-1]["x"] > 30:
                    self.add_row(kind, what, y, part)
                    part = []
                part.append(m)
            self.add_row(kind, what, y, part)
        self.rows.sort(key=lambda r: (r["y"], r["x1"]))

    def add_row(self, kind, what, y, ms):
        row = {"kind": kind, "what": what, "y": y, "x1": ms[0]["x"], "x2": ms[-1]["x"], "machines": ms,
               "causes": []}
        row["name"] = {"assembler": what, "furnace": f"{what} furnaces", "lab": "labs",
                       "drill": f"{what} drills"}[kind]
        self.rows.append(row)
        for m in ms:
            self.row_of[m["u"]] = row

    def row_title(self, row):
        return f"{row['name']} x{len(row['machines'])} @ y={num(row['y'])} x={num(row['x1'])}..{num(row['x2'])}"

    def row_state(self, row):
        c = Counter()
        for m in row["machines"]:
            st = m.get("st") or "?"
            c["working" if st == "working" else "starved" if st in STARVED else
              "blocked" if st in BLOCKED else st] += 1
        return c

    def state_text(self, row):
        c = self.row_state(row)
        order = ["working", "starved", "blocked"]
        keys = [k for k in order if c[k]] + sorted(k for k in c if k not in order)
        return ", ".join(f"{c[k]} {k}" for k in keys)

    def who(self, e):
        """Short name of what an inserter serves."""
        if e is None:
            return "nothing"
        row = self.row_of.get(e.get("u"))
        if row:
            return f"{row['name']} @ y={num(row['y'])}"
        return f"{e['n']} {at(e)}"


# --- findings --------------------------------------------------------------------------------

class Report:
    def __init__(self):
        self.items = []

    def add(self, sev, cat, text, where=None, **extra):
        f = {"sev": sev, "cat": cat, "text": text}
        if where:
            f["x"], f["y"] = where[0], where[1]
        f.update(extra)
        self.items.append(f)

    def sorted(self):
        order = ["power", "enemy", "loss", "row", "belt", "inserter", "furnace", "drill", "lab", "chest",
                 "plan", "stock"]
        rank = {c: i for i, c in enumerate(order)}
        return sorted(self.items, key=lambda f: (-f["sev"], rank.get(f["cat"], 99), bool(f.get("follows"))))


def listing(points, limit=6):
    pts = [at(*p) for p in points[:limit]]
    more = len(points) - limit
    return " ".join(pts) + (f" +{more} more" if more > 0 else "")


def dist(a, b):
    return ((a["x"] - b["x"]) ** 2 + (a["y"] - b["y"]) ** 2) ** 0.5


def load_plans(F):
    """Plans with, per entity, whether it stands (and stands as planned)."""
    live = {(e["n"], e["x"], e["y"]): e for e in F.ents}
    plans = []
    for path in sorted(PLANS.glob("*.json")):
        try:
            plan = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        ents = plan.get("entities", [])
        for p in ents:
            p["_live"] = live.get((p["item"], p["x"], p["y"]))
        plans.append({"name": path.stem, "entities": ents})
    return plans


def check_plans(F, plans, R, state):
    tiles = {}   # tile -> (plan name, planned entity) for what is planned but missing
    prev = state.get("plans", {})
    out, standing_now = [], {}
    for plan in plans:
        name, ents = plan["name"], plan["entities"]
        standing = [p for p in ents if p["_live"]]
        missing = [p for p in ents if not p["_live"]]
        key = lambda p: f"{p['item']}@{num(p['x'])},{num(p['y'])}"
        standing_now[name] = [key(p) for p in standing]
        was = set(prev.get(name, []))
        gone, replaced, never = [], [], []
        for p in missing:
            d = DNUM.get(p.get("dir", "north"), 0)
            for t in F.footprint(p["item"], p["x"], p["y"], d):
                tiles[t] = (name, p)
            if key(p) in was:
                other = F.tile.get(F.footprint(p["item"], p["x"], p["y"], d)[0])
                (replaced if other else gone).append((p, other))
            else:
                never.append(p)
        if gone:
            kinds = Counter(p["item"] for p, _ in gone)
            R.add(3, "loss", f"plan {name}: {len(gone)} entities stood at the last run and are gone "
                  f"(destroyed or removed): " + ", ".join(f"{n} {k}" for k, n in kinds.most_common())
                  + " at " + listing([(p["x"], p["y"]) for p, _ in gone]), (gone[0][0]["x"], gone[0][0]["y"]))
        if replaced:
            R.add(1, "plan", f"plan {name}: {len(replaced)} entities were replaced by something else since "
                  f"the last run, e.g. {replaced[0][0]['item']} -> {replaced[0][1]['n']} at "
                  + listing([(p["x"], p["y"]) for p, _ in replaced], 4))
        # Standing, but not as planned.
        wrong = []
        for p in standing:
            e = p["_live"]
            if e["t"] in BELTS and "dir" in p and DNAME.get(e.get("d", 0)) != p["dir"]:
                wrong.append((p, f"faces {DNAME.get(e.get('d', 0))}, plan says {p['dir']}"))
            elif e["t"] == "underground-belt" and p.get("ug") and e.get("ug") != p["ug"]:
                wrong.append((p, f"is an underground {e.get('ug')}, plan says {p['ug']}"))
            elif e["t"] == "assembling-machine" and p.get("recipe") and e.get("recipe") != p["recipe"]:
                wrong.append((p, f"makes {e.get('recipe') or 'nothing (no recipe set)'}, plan says {p['recipe']}"))
            elif e["t"] == "inserter" and p.get("drop") and e.get("dp"):
                dx, dy = e["dp"][0] - e["x"], e["dp"][1] - e["y"]
                real = ("east" if dx > 0 else "west") if abs(dx) > abs(dy) else ("south" if dy > 0 else "north")
                if real != p["drop"]:
                    wrong.append((p, f"drops {real}, plan says {p['drop']}"))
        for p, why in wrong[:12]:
            R.add(3, "plan", f"plan {name}: {p['item']} at {at(p)} {why}", (p["x"], p["y"]))
        if len(wrong) > 12:
            R.add(3, "plan", f"plan {name}: {len(wrong) - 12} more entities stand the wrong way")
        def occupant(p):
            o = F.tile.get(F.footprint(p["item"], p["x"], p["y"], DNUM.get(p.get("dir", "north"), 0))[0])
            return o["n"] if o else None
        info = {"name": name, "total": len(ents), "standing": len(standing), "gone": len(gone),
                "wrong": len(wrong), "missing": [[p["item"], p["x"], p["y"], occupant(p)] for p in missing]}
        out.append(info)
    return out, tiles, standing_now


# --- power -----------------------------------------------------------------------------------

GENERATING = ("generator", "solar-panel", "burner-generator")   # a network with one of these makes its own power


def networks(ents, protos, flows=None):
    """Electric networks of a scan: ([info, main network first (most poles and users)], entities
    outside any pole's supply area). Solar panels count as generators: a remote radar on its
    own panels is not a dead island."""
    nets = defaultdict(lambda: {"poles": [], "gens": [], "users": []})
    loose = []
    for e in ents:
        if e["t"] == "electric-pole":
            nets[e.get("en", 0)]["poles"].append(e)
            continue
        if "conn" not in e:
            continue
        if not e.get("en"):
            loose.append(e)
            continue
        nets[e["en"]]["gens" if e["t"] in GENERATING else "users"].append(e)
    flows = {n["id"]: n for n in flows or []}
    info = []
    for nid, n in nets.items():
        cap = sum(protos.get(g["n"], {}).get("gen_w", 0) for g in n["gens"])
        made = sum(as_dict(flows.get(nid, {}).get("made")).values())
        used = sum(as_dict(flows.get(nid, {}).get("used")).values())
        want = sum(protos.get(u["n"], {}).get("max_w", 0) for u in n["users"])
        pts = n["poles"] or n["users"] or n["gens"]
        box = (min(p["x"] for p in pts), min(p["y"] for p in pts), max(p["x"] for p in pts), max(p["y"] for p in pts))
        info.append({"id": nid, "poles": len(n["poles"]), "generators": len(n["gens"]), "users": len(n["users"]),
                     "capacity_w": cap, "made_w": made, "used_w": used, "if_all_ran_w": want, "box": box, "_n": n})
    # The grid is the network with the most poles and users on it, not the one with the largest
    # generators: the north-west plant (166 poles, 59 MW behind its black-start switch) outgrew
    # the base's own engines (45 MW on 4,700 poles) and became "main", so the base counted as an
    # island and every tie was drawn to the plant's site and refused there (2026-12-20: no tie
    # built for a day, five roboports and two copper fields stood without power).
    info.sort(key=lambda i: (-(i["poles"] + i["users"]), -i["capacity_w"]))
    return info, loose


def nearest_poles(n, main):
    """(distance, island pole, main-network pole) of the closest pair, or None."""
    best = None
    for a in n["poles"]:
        for b in main["_n"]["poles"]:
            d = dist(a, b)
            if best is None or d < best[0]:
                best = (d, a, b)
    return best


def island_ties(info):
    """Islands with machines on them (not the main network) and the pole pair that would join
    each: what runtime/power-ties.json holds for bin/power2 ties."""
    main, out = (info[0] if info else None), []
    for i in info[1:]:
        n = i["_n"]
        if not n["poles"] or not n["users"]:
            continue
        best = nearest_poles(n, main)
        if not best:
            continue
        out.append({"box": i["box"], "poles": i["poles"], "users": len(n["users"]),
                    "generators": i["generators"], "kinds": dict(Counter(u["n"] for u in n["users"])),
                    "if_all_ran_w": i["if_all_ran_w"], "dist": round(best[0], 1),
                    "a": [best[1]["x"], best[1]["y"], best[1]["n"]],
                    "b": [best[2]["x"], best[2]["y"], best[2]["n"]]})
    return out


def check_power(F, R, plans=()):
    poles = [e for e in F.ents if e["t"] == "electric-pole"]
    info, loose = networks(F.ents, F.protos, F.summary.get("networks"))
    main = info[0] if info else None
    ties = island_ties(info)   # islands with machines on them: runtime/power-ties.json, for bin/power2 ties
    for i in info[1:]:
        n = i["_n"]
        if not n["poles"]:
            continue
        best = nearest_poles(n, main)   # nearest pair of poles between this island and the main network
        kinds = Counter(u["n"] for u in n["users"])
        users = ", ".join(f"{c} {k}" for k, c in kinds.most_common(4)) or "nothing"
        text = (f"network of {i['poles']} poles at x={num(i['box'][0])}..{num(i['box'][2])} "
                f"y={num(i['box'][1])}..{num(i['box'][3])} has "
                + ("no generator" if not i["generators"] else f"its own {i['generators']} generators")
                + f" and is not wired to the main network; on it: {users}")
        if best:
            reach = min(F.protos.get(best[1]["n"], {}).get("wire", 7.5), F.protos.get(best[2]["n"], {}).get("wire", 7.5))
            text += (f". Nearest poles: {at(best[1])} and {at(best[2])}, {best[0]:.1f} tiles apart "
                     f"(wire reach {num(reach)})" + (": add a pole between them" if best[0] > reach
                                                       else ": within reach but not wired, connect them"))
            mid = ((best[1]["x"] + best[2]["x"]) / 2, (best[1]["y"] + best[2]["y"]) / 2)
            todo = [(plan["name"], p) for plan in plans for p in plan["entities"]
                    if not p["_live"] and "pole" in p["item"] and abs(p["x"] - mid[0]) < 12 and abs(p["y"] - mid[1]) < 12]
            if todo:
                text += (f". Plan {todo[0][0]} has {len(todo)} poles around there that are not built: "
                         + listing([(p["x"], p["y"]) for _, p in todo], 5))
        sev = 3 if n["users"] and not i["generators"] else 1
        R.add(sev, "power", text, (i["box"][0], i["box"][1]))
    try:
        from .paths import write_atomic
        write_atomic(ROOT / "runtime" / "power-ties.json", json.dumps({"ties": ties}, indent=1))
    except Exception:
        pass
    if loose:
        by = Counter(e["n"] for e in loose)
        near = []
        for e in loose[:400]:
            d = min((dist(e, p) for p in poles), default=999)
            near.append(d)
        R.add(3, "power", f"{len(loose)} machines are outside any pole's supply area: "
              + ", ".join(f"{c} {k}" for k, c in by.most_common(5)) + " at "
              + listing([(e["x"], e["y"]) for e in loose])
              + (f" (nearest pole {min(near):.1f}..{max(near):.1f} tiles away; a small pole supplies 2.5)" if near else ""),
              (loose[0]["x"], loose[0]["y"]))
    dead = [e for e in F.ents if e.get("st") == "no_power" and e.get("conn")
            and any(i["id"] == e.get("en") and i["generators"] for i in info)]
    if dead:
        R.add(3, "power", f"{len(dead)} machines report no power although their network has generators: "
              + listing([(e["x"], e["y"]) for e in dead]), (dead[0]["x"], dead[0]["y"]))
    low = [e for e in F.ents if e.get("st") == "low_power"]
    if low:
        R.add(3, "power", f"{len(low)} machines run on low power (brown-out): demand is above what the "
              f"engines deliver; e.g. " + listing([(e["x"], e["y"]) for e in low], 4), (low[0]["x"], low[0]["y"]))
    boilers = [e for e in F.ents if e["t"] == "boiler"]
    for b in boilers:
        fuel = sum(as_dict(b.get("fuel")).values())
        if b.get("st") == "no_fuel" or (fuel == 0 and not b.get("burning")):
            R.add(3, "power", f"boiler at {at(b)} has no fuel: " + feed_cause(F, b, FUELS, "coal"), (b["x"], b["y"]))
        elif fuel <= 1 and b.get("st") == "working":
            R.add(2, "power", f"boiler at {at(b)} is down to {fuel} fuel: coal arrives slower than it burns; "
                  + feed_cause(F, b, FUELS, "coal"), (b["x"], b["y"]))
        elif b.get("st") not in ("working", "normal", None, "full_output", "low_temperature"):
            R.add(2, "power", f"boiler at {at(b)}: {b.get('st')}", (b["x"], b["y"]))
    idle = [g for g in F.ents if g["t"] == "generator" and g.get("st") not in ("working", "normal")]
    if idle and main and main["used_w"] > 0.9 * max(1, main["made_w"]):
        R.add(2, "power", f"{len(idle)} steam engines are not running ({Counter(g.get('st') for g in idle).most_common(1)[0][0]}): "
              + listing([(g["x"], g["y"]) for g in idle], 4), (idle[0]["x"], idle[0]["y"]))
    if main:
        steam = sum(1 for b in boilers if b.get("st") == "working") * 1.8e6
        cap = min(main["capacity_w"], steam) if boilers else main["capacity_w"]
        main["boiler_limited_w"] = cap
        if cap and main["made_w"] > 0.9 * cap:
            R.add(3 if main["made_w"] > 0.98 * cap else 2, "power",
                  f"power is at its limit: {main['made_w'] / 1e6:.1f} MW made of {cap / 1e6:.1f} MW capacity "
                  f"({len(main['_n']['gens'])} engines, {len(boilers)} boilers): add boilers and engines")
        elif cap and main["if_all_ran_w"] > cap:
            R.add(1, "power", f"if every machine ran at once it would draw {main['if_all_ran_w'] / 1e6:.1f} MW; "
                  f"capacity is {cap / 1e6:.1f} MW (now {main['made_w'] / 1e6:.1f} MW)")
    for i in info:
        del i["_n"]
    return info


# --- why a machine gets nothing ----------------------------------------------------------------

def origin_hint(F, b, plan_tiles):
    """Why nothing enters belt b (a belt with no belt behind it and no feeder)."""
    d = b.get("d", 0)
    dx, dy = DIRS.get(d, (0, -1))
    x, y = int(b["x"] // 1), int(b["y"] // 1)
    if b["t"] == "underground-belt" and b.get("ug") == "output":
        if not b.get("pair"):
            return "it is an underground exit with no entrance within reach behind it"
        return "its underground entrance gets nothing"
    hints = []
    for tx, ty, side in ((x - dx, y - dy, "behind"), (x - dy, y + dx, "beside"), (x + dy, y - dx, "beside")):
        other = F.tile.get((tx, ty))
        planned = plan_tiles.get((tx, ty))
        if planned and planned[1]["item"] in BELTS:
            hints.append(f"plan {planned[0]} wants a {planned[1]['item']} at {at(planned[1])} ({side} it) that is not built")
        elif other and other["t"] in BELTS and side == "behind":
            od = other.get("d", 0)
            if other["t"] == "underground-belt" and other.get("ug") == "input":
                hints.append(f"the {other['n']} behind it at {at(other)} dives under it"
                             + ("" if other.get("pair") else " and has no exit"))
            else:
                hints.append(f"the {other['n']} behind it at {at(other)} faces {DNAME.get(od)} and does not feed it")
    return "; ".join(hints) if hints else "nothing stands behind it"


def source_text(F, feeders):
    rows, others = [], []
    for f in feeders:
        src = f if f["t"] == "mining-drill" else F.by_u.get(f.get("pt"))
        row = F.row_of.get(src["u"]) if src else None
        if row:
            if row not in rows:
                rows.append(row)
        elif src:
            others.append(f"{src['n']} {at(src)}")
    parts = [f"{F.row_title(r)} ({F.state_text(r)})" for r in rows[:3]] + others[:2]
    return "; ".join(parts)


def source_rows(F, feeders):
    ids = []
    for f in feeders:
        src = f if f["t"] == "mining-drill" else F.by_u.get(f.get("pt"))
        row = F.row_of.get(src["u"]) if src else None
        if row and id(row) not in ids:
            ids.append(id(row))
    return tuple(sorted(ids))


def trace_supply(F, belt_u, wanted, plan_tiles):
    """Walk the belt back from belt_u looking for `wanted` (a set of item names; None = anything).
    Returns (kind, text, key): kind in here/thin/dry/nofeed."""
    order = F.upstream(belt_u)
    start = F.belts[belt_u]
    has = lambda b: (set(F.items_on(b)) & wanted) if wanted else set(F.items_on(b))
    name = "/".join(sorted(wanted)) if wanted else "anything"
    if has(start):
        return "here", "", None
    found, feeders, origins = None, [], []
    for u, d in order:
        b = F.belts[u]
        if found is None and has(b):
            found = (b, d)
        for f in F.feeders.get(u, ()):
            if not wanted or (F.gives(f) & wanted) or not F.gives(f):
                feeders.append(f)
        if not F.inp.get(u) and not F.feeders.get(u):
            origins.append(b)
    if found:
        b, d = found
        full = sum(1 for u, dd in order if dd <= 40 and has(F.belts[u]))
        text = (f"the belt at {at(start)} is empty; the nearest {name} is {d} tiles upstream at {at(b)} "
                f"({full} of the {min(len(order), 41)} tiles upstream carry any): supply is thinner than demand")
        src = source_text(F, feeders)
        if src:
            text += f"; source: {src}"
        return "thin", text, ("thin", name, source_rows(F, feeders))
    if feeders:
        return "dry", (f"the belt at {at(start)} is connected but empty all the way back ({len(order)} tiles) "
                       f"to its source: {source_text(F, feeders)}"), ("dry", name, source_rows(F, feeders))
    if not origins:
        return "nofeed", (f"the belt at {at(start)} is a closed loop of {len(order)} tiles with nothing "
                          f"putting {name} on it"), ("loop", belt_u)
    o = min(origins, key=lambda b: dist(b, start))
    others = f" (and {len(origins) - 1} other dead starts upstream)" if len(origins) > 1 else ""
    return "nofeed", (f"the belt at {at(start)} is empty and nothing feeds it: walking it back {len(order)} tiles, "
                      f"it starts at {at(o)} facing {DNAME.get(o.get('d', 0))}{others}; "
                      f"{origin_hint(F, o, plan_tiles)}"), ("nofeed", o["u"])


def feed_cause(F, m, wanted, label, plan_tiles=None):
    """Why machine m gets no `wanted`: returns one sentence."""
    kind, text, key = feed_diagnosis(F, m, wanted, label, plan_tiles or {})
    return text


def feed_diagnosis(F, m, wanted, label, plan_tiles):
    givers = F.givers.get(m["u"], [])
    if not givers:
        return "noinserter", f"no inserter puts anything into it (e.g. {at(m)})", ("noinserter", label)
    exact, unknown, carried = [], [], set()
    for ins in givers:
        src = F.by_u.get(ins.get("pt"))
        if src is None:
            unknown.append(ins)
        elif src["t"] in BELTS:
            made, seen = F.label(src["u"])
            carried |= made | seen
            if wanted is None or (made | seen) & wanted:
                exact.append(ins)
            elif not made and not seen:
                unknown.append(ins)
        else:
            has = F.gives(ins)
            carried |= has
            if wanted is None or has & wanted:
                exact.append(ins)
            elif not has:
                unknown.append(ins)
    if not exact and not unknown:
        return "wrongbelt", (f"no belt or chest next to it brings {label}; its inserters reach only "
                             f"{', '.join(sorted(carried)) or 'nothing'} (e.g. {at(m)})"), ("wrongbelt", label)
    results = []
    for ins in exact + unknown:
        if ins.get("st") == "no_power" or ins.get("conn") is False:
            results.append(("nopower", f"its {ins['n']} at {at(ins)} has no power", ("nopower", label)))
            continue
        src = F.by_u.get(ins.get("pt"))
        if src is None:
            results.append(("nosource", f"its {ins['n']} at {at(ins)} picks up from an empty tile "
                            f"{at(*ins['pu'])}", ("nosource", label, m["y"])))
        elif src["t"] in BELTS:
            results.append(trace_supply(F, src["u"], wanted, plan_tiles))
        elif src["t"] == "container":
            results.append(("dry", f"the chest at {at(src)} it is fed from has no {label}", ("chest", src["u"])))
        else:
            row = F.row_of.get(src["u"])
            results.append(("dry", f"it is fed straight from {F.who(src)}"
                            + (f" ({F.state_text(row)})" if row else f" ({src.get('st')})"), ("direct", src["u"])))
    rank = {"here": 0, "thin": 1, "dry": 2, "nopower": 3, "nosource": 4, "nofeed": 5}
    # the inserter known to carry the item decides; otherwise the best of the unknown ones
    pool = results[:len(exact)] or results
    return min(pool, key=lambda r: rank.get(r[0], 9))


def drain_cause(F, m, plan_tiles):
    """Why machine m cannot get rid of its product."""
    if m["t"] == "mining-drill":
        target = F.by_u.get(m.get("dt"))
        if target is None:
            return "noinserter", f"drops onto nothing at {at(*m['dp'])}" if m.get("dp") else "drops onto nothing", ("nodrop",)
        takers = [m]
    else:
        takers = F.takers.get(m["u"], [])
        if not takers:
            return "noinserter", f"no inserter takes the product out (e.g. {at(m)})", ("notaker",)
    best = None
    for ins in takers:
        target = F.by_u.get(ins.get("dt"))
        if ins is not m and (ins.get("st") == "no_power" or ins.get("conn") is False):
            res = ("nopower", f"the output {ins['n']} at {at(ins)} has no power", ("nopower",))
        elif target is None:
            res = ("nodrop", f"the output {ins['n']} at {at(ins)} drops onto an empty tile", ("nodrop",))
        elif target["t"] == "container":
            res = ("chest", f"the chest at {at(target)} is full", ("chest", target["u"]))
        elif target["t"] in BELTS and ins is not m and ins.get("st") not in BLOCKED:
            # the inserter is still swinging: the belt is not what holds the machine up
            rec = F.recipes.get(m.get("recipe"), {})
            can = max((a * m.get("cs", 1) / max(rec.get("time", 1), 0.01) * 60 for a in rec.get("prod", {}).values()), default=0)
            if can <= 55:
                continue
            res = ("slowinserter", f"the output belt is not full ({sum(F.items_on(target).values())} items on the tile at {at(target)}): "
                   f"the single output {ins['n']} (e.g. {at(ins)}) moves about 50 items/min while each machine can make "
                   f"{can:.0f}/min. Add machines (one inserter each) or a second output inserter", ("slowinserter",))
        elif target["t"] in BELTS:
            order = F.downstream(target["u"])
            users, ends = [], []
            for u, d in order:
                users += F.pickers.get(u, [])
                if not F.out.get(u):
                    ends.append(F.belts[u])
            if not users:
                e = ends[0] if ends else F.belts[target["u"]]
                planned = None
                if ends:
                    dx, dy = DIRS.get(e.get("d", 0), (0, -1))
                    planned = plan_tiles.get((int(e["x"] // 1) + dx, int(e["y"] // 1) + dy))
                res = ("noconsumer", f"nothing takes from the output belt: it runs {len(order)} tiles and ends at {at(e)}"
                       + (f" (plan {planned[0]} continues it there: not built yet)" if planned else ""), ("noconsumer", e["u"]))
            else:
                st = Counter()
                names = Counter()
                for i in users:
                    st["working" if i.get("st") == "working" else "idle" if i.get("st") in BLOCKED
                       else "waiting" if i.get("st") in STARVED else i.get("st")] += 1
                    names[F.who(F.by_u.get(i.get("dt")))] += 1
                res = ("backed", f"the output belt is full: its {len(users)} downstream inserters take less than is made "
                       f"({', '.join(f'{n} {k}' for k, n in st.most_common())}); they serve "
                       + ", ".join(k for k, _ in names.most_common(4)), ("backed", ends[0]["u"] if ends else 0))
        else:
            res = ("backed", f"{F.who(target)} it feeds is full", ("direct", target["u"]))
        rank = {"backed": 0, "chest": 1, "slowinserter": 2, "noconsumer": 3, "nopower": 4, "nodrop": 5}
        if best is None or rank.get(res[0], 9) < rank.get(best[0], 9):
            best = res
    return best or ("here", "", None)


def need_per_min(F, row, label):
    """What the row would use of an ingredient per minute if every machine ran."""
    total = 0
    for m in row["machines"]:
        if m["t"] == "lab":
            res = F.summary.get("research") or {}
            total += as_dict(res.get("packs")).get(label, 0) * 60 / max(res.get("unit_seconds", 60), 0.01)
        else:
            rec = F.recipes.get(m.get("recipe"), {})
            total += rec.get("ing", {}).get(label, 0) * m.get("cs", 1) / max(rec.get("time", 1), 0.01) * 60
    return total


def missing_of(F, m):
    """[(label, wanted set or None)] of what machine m waits for."""
    st, t = m.get("st"), m["t"]
    out = []
    inp = as_dict(m.get("inp"))
    if t == "lab":
        for pack, amount in as_dict((F.summary.get("research") or {}).get("packs")).items():
            if inp.get(pack, 0) < 1:
                out.append((pack, {pack}))
        return out
    if "fuel" in m and (st == "no_fuel" or not as_dict(m.get("fuel"))):
        out.append(("fuel", set(FUELS)))
    rec = F.recipes.get(m.get("recipe"))
    if rec and st in STARVED:
        for name, amount in rec["ing"].items():
            if inp.get(name, 0) < amount:
                out.append((name, {name}))
    elif st in STARVED and st != "no_fuel" and not rec:
        out.append(("ore", None))
    return out


def check_rows(F, R, plan_tiles):
    for row in F.rows:
        ms = row["machines"]
        state = F.row_state(row)
        causes = defaultdict(lambda: {"n": 0, "where": None})
        waits, arriving = Counter(), Counter()
        for m in ms:
            st = m.get("st")
            if st in STARVED or (m["t"] == "furnace" and "fuel" in m and not as_dict(m.get("fuel"))):
                for label, wanted in missing_of(F, m):
                    waits[label] += 1
                    kind, text, key = feed_diagnosis(F, m, wanted, label, plan_tiles)
                    if kind == "here":
                        arriving[label] += 1
                        # the item lies in front of the inserter: is one inserter simply too slow?
                        rec = F.recipes.get(m.get("recipe"), {})
                        need = rec.get("ing", {}).get(label, 0) * m.get("cs", 1) / max(rec.get("time", 1), 0.01) * 60
                        if need <= 75:
                            continue
                        kind, key = "slowinput", ("slowinput",)
                        text = (f"{label} lies on the belt in front of them, but one inserter brings about 50/min "
                                f"(long-handed 70) and each machine could use {need:.0f}/min: the machines run at a "
                                f"fraction of their speed. More machines, or a second input inserter each")
                    c = causes[(label, kind, key)]
                    c["n"] += 1
                    c.setdefault("text", text)
                    c["where"] = c["where"] or (m["x"], m["y"])
            elif st in BLOCKED:
                kind, text, key = drain_cause(F, m, plan_tiles)
                if kind == "here":
                    continue
                c = causes[("output", kind, key)]
                c["n"] += 1
                c.setdefault("text", text)
                c["where"] = c["where"] or (m["x"], m["y"])
            elif st == "no_minable_resources":
                c = causes[("ore", "exhausted", None)]
                c["n"] += 1
                c.setdefault("text", "no ore left under the drill")
                c["where"] = c["where"] or (m["x"], m["y"])
        row["waits"] = {k: (f"{n}" if arriving[k] < n else f"{n}, though it lies on the belt in front of them")
                        for k, n in waits.items()}
        row["state"] = dict(state)
        n = len(ms)
        for (label, kind, key), c in sorted(causes.items(), key=lambda kv: -kv[1]["n"]):
            cause = {"what": label, "kind": kind, "machines": c["n"], "text": c["text"], "at": c["where"]}
            row["causes"].append(cause)
            if label == "output":
                sev = 1 if kind in ("backed", "chest") else 2
                verb = "cannot unload" if row["kind"] == "drill" else "are output-blocked"
                R.add(sev, "row", f"{F.row_title(row)}: {c['n']} of {n} {verb}: {c['text']}", c["where"])
            elif kind == "exhausted":
                R.add(2, "drill", f"{F.row_title(row)}: {c['n']} of {n} drills have no ore left, e.g. {at(*c['where'])}", c["where"])
            else:
                hard = kind in ("nofeed", "noinserter", "wrongbelt", "nosource", "nopower")
                sev = 3 if (hard or state["working"] == 0) else 2
                if (kind == "wrongbelt" and row["kind"] == "lab") or kind == "slowinput":
                    sev = 2
                text, follows = c["text"], False
                if kind in ("thin", "dry"):
                    srcs = [r for r in F.rows if id(r) in (key[2] if key and len(key) > 2 else ())]
                    follows = any(F.row_state(r)["starved"] for r in srcs)
                    if kind == "thin" and label in F.summary.get("flows", {}):
                        fl = F.summary["flows"][label]
                        text += (f". {label}: {fl[0]:.0f}/min made and {fl[1]:.0f}/min used in the whole factory; "
                                 f"this row alone needs {need_per_min(F, row, label):.0f}/min flat out")
                    if follows:
                        text += " [follows from the starved source row: fix that first]"
                cause["follows"] = follows
                verb = "are limited by their input inserter" if kind == "slowinput" else f"wait for {label}"
                R.add(sev, "row", f"{F.row_title(row)}: {c['n']} of {n} {verb}: {text}", c["where"], follows=follows)
        if row["kind"] == "assembler" and row["what"] == "no recipe":
            R.add(2, "row", f"{len(ms)} assembling machines have no recipe set: " + listing([(m["x"], m["y"]) for m in ms]),
                  (ms[0]["x"], ms[0]["y"]))
        if row["kind"] == "drill":
            low = [m for m in ms if 0 < m.get("left", 0) < 2000 and m.get("st") != "no_minable_resources"]
            if low:
                R.add(1, "drill", f"{F.row_title(row)}: {len(low)} drills have under 2000 ore left: "
                      + listing([(m["x"], m["y"]) for m in low], 4), (low[0]["x"], low[0]["y"]))


# --- inserters, belts, chests ------------------------------------------------------------------

def accepts(F, target):
    """Item names a machine can take from an inserter; None = anything."""
    if target is None:
        return None
    t = target["t"]
    if t == "assembling-machine":
        rec = F.recipes.get(target.get("recipe"))
        return set(rec["ing"]) if rec else None
    if t == "furnace":
        rec = F.recipes.get(target.get("recipe"))
        return (set(rec["ing"]) | FUELS) if rec else None
    if t == "lab":
        packs = as_dict((F.summary.get("research") or {}).get("packs"))
        return None if not packs else {n for n in F.summary.get("flows", {}) if n.endswith("science-pack")} | set(packs)
    if t == "boiler":
        return set(FUELS)
    if t == "ammo-turret":
        return {"firearm-magazine", "piercing-rounds-magazine", "uranium-rounds-magazine"}
    return None


def check_inserters(F, R, plan_tiles):
    nothing_from, nothing_to, waiting_plan, wrong, jams = [], [], Counter(), [], defaultdict(list)
    for e in F.ents:
        if e["t"] != "inserter":
            continue
        pu, dp = e.get("pu"), e.get("dp")
        ptile, dtile = (int(pu[0] // 1), int(pu[1] // 1)), (int(dp[0] // 1), int(dp[1] // 1))
        src, dst = F.by_u.get(e.get("pt")), F.by_u.get(e.get("dt"))
        for target, tile, bucket, word in ((e.get("pt"), ptile, nothing_from, "from"), (e.get("dt"), dtile, nothing_to, "to")):
            if target is not None:
                continue
            if tile in plan_tiles:
                waiting_plan[plan_tiles[tile][0]] += 1
            else:
                there = F.tile.get(tile)
                bucket.append((e, f"{there['n']} (holds nothing)" if there else "an empty tile"))
        # belt -> machine: does the belt carry anything the machine takes?
        if src and dst and src["t"] in BELTS and dst["t"] not in BELTS:
            ok = accepts(F, dst)
            made, seen = F.label(src["u"])
            here = set(F.items_on(src))
            if ok is not None and (made | seen) and not ((made | seen) & ok) and dst["t"] != "container":
                wrong.append((e, f"feeds {F.who(dst)} from a belt that only carries {', '.join(sorted(made | seen))} "
                              f"(the machine takes {', '.join(sorted(ok - FUELS)) or 'fuel'}): wrong belt or wrong way round"))
            elif ok is not None and here and not (here & ok) and e.get("st") in STARVED:
                jams[(src["u"])].append((e, dst, here - ok))
        # machine -> belt: is the product at home on that belt?
        if src and dst and dst["t"] in BELTS and src["t"] in ("assembling-machine", "furnace"):
            prod = set(F.recipes.get(src.get("recipe"), {}).get("prod", {}))
            ing = set(F.recipes.get(src.get("recipe"), {}).get("ing", {}))
            up = set()
            for u, d in F.upstream(dst["u"]):
                for f in F.feeders.get(u, ()):
                    if f is not e:
                        up |= F.gives(f)
            if prod and up and not (up & prod):
                wrong.append((e, f"drops {', '.join(sorted(prod))} from {F.who(src)} onto a belt that carries "
                              f"{', '.join(sorted(up))}" + (": that is its own input belt, the inserter is the wrong way round"
                                                             if up & ing else ": it mixes two products on one belt")))
    for bucket, word in ((nothing_from, "pick up from"), (nothing_to, "drop onto")):
        if bucket:
            kinds = Counter(what for _, what in bucket)
            R.add(2, "inserter", f"{len(bucket)} inserters {word} {kinds.most_common(1)[0][0]} and can never work: "
                  + listing([(e["x"], e["y"]) for e, _ in bucket]), (bucket[0][0]["x"], bucket[0][0]["y"]))
    for e, why in wrong[:10]:
        R.add(3, "inserter", f"{e['n']} at {at(e)} {why}", (e["x"], e["y"]))
    if len(wrong) > 10:
        R.add(3, "inserter", f"{len(wrong) - 10} more inserters serve the wrong belt")
    for u, lst in jams.items():
        b = F.belts[u]
        items = sorted(set().union(*(x[2] for x in lst)))
        up = None
        for uu, d in F.upstream(u):
            for f in F.feeders.get(uu, ()):
                if F.gives(f) & set(items):
                    up = f
                    break
            if up:
                break
        R.add(3, "belt", f"belt at {at(b)} carries {', '.join(items)}, which {F.who(lst[0][1])} does not take: "
              f"the inserter at {at(lst[0][0])} is jammed behind it"
              + (f"; it comes from the {up['n']} at {at(up)}" if up else ""), (b["x"], b["y"]))
    return dict(waiting_plan)


def check_belts(F, R, plan_tiles):
    # Dead ends.
    ends_open, ends_plan = [], Counter()
    for u, b in F.belts.items():
        if F.out.get(u):
            continue
        if b["t"] == "underground-belt" and b.get("ug") == "input":
            if not b.get("pair"):
                planned = any(p[1]["item"] == "underground-belt" for t, p in plan_tiles.items()
                              if abs(t[0] - b["x"]) < 6 and abs(t[1] - b["y"]) < 6)
                if planned:
                    ends_plan["underground exits"] += 1
                else:
                    R.add(2, "belt", f"underground entrance at {at(b)} facing {DNAME.get(b.get('d', 0))} has no exit "
                          f"within reach: what goes in never comes out", (b["x"], b["y"]))
            continue
        # a terminal run with a consumer on it is a normal row end
        run, cur, used = 0, u, False
        while cur is not None and run < 60:
            if F.pickers.get(cur):
                used = True
                break
            ins = F.inp.get(cur, [])
            if len(ins) != 1 or F.belts[ins[0]]["t"] == "splitter":
                break
            cur, run = ins[0], run + 1
        if used:
            continue
        dx, dy = DIRS.get(b.get("d", 0), (0, -1))
        front = [(int(b["x"] // 1) + dx, int(b["y"] // 1) + dy)]
        if b["t"] == "splitter":
            front = [(t[0] + dx, t[1] + dy) for t in F.footprint(b["n"], b["x"], b["y"], b.get("d", 0))]
        planned = next((plan_tiles[t] for t in front if t in plan_tiles), None)
        if planned:
            ends_plan[planned[0]] += 1
            continue
        ahead = F.tile.get(front[0])
        if ahead is None:
            why = "ends in the open"
        elif ahead["t"] in BELTS:
            why = f"runs into the {ahead['n']} at {at(ahead)} facing {DNAME.get(ahead.get('d', 0))}, which does not take it"
        else:
            why = f"ends against the {ahead['n']} at {at(ahead)} (belts do not load machines: an inserter is needed)"
        ends_open.append((b, why, sum(F.items_on(b).values())))
    ends_open.sort(key=lambda t: -t[2])
    full = [t for t in ends_open if t[2] > 0]
    for b, why, n in full[:8]:
        R.add(2, "belt", f"belt at {at(b)} facing {DNAME.get(b.get('d', 0))} {why}; nothing takes from it and "
              f"{n} items are stuck on its last tile", (b["x"], b["y"]))
    rest = [t for t in ends_open if t[2] == 0] + full[8:]
    if rest:
        R.add(1, "belt", f"{len(rest)} belts end with no consumer (empty so far): "
              + listing([(b["x"], b["y"]) for b, _, _ in rest]), (rest[0][0]["x"], rest[0][0]["y"]))
    # Underground exits without an entrance.
    lone = [b for b in F.belts.values() if b["t"] == "underground-belt" and b.get("ug") == "output" and not b.get("pair")]
    lone = [b for b in lone if not any(abs(t[0] - b["x"]) < 6 and abs(t[1] - b["y"]) < 6 for t in plan_tiles)]
    if lone:
        R.add(2, "belt", f"{len(lone)} underground exits have no entrance: " + listing([(b["x"], b["y"]) for b in lone]),
              (lone[0]["x"], lone[0]["y"]))
    # Two kinds of item on one belt in front of a consumer.
    mixed = {}
    for u, pickers in F.pickers.items():
        b = F.belts[u]
        here = F.items_on(b)
        if len(here) < 2:
            continue
        for ins in pickers:
            dst = F.by_u.get(ins.get("dt"))
            if dst is None or dst["t"] in BELTS or dst["t"] == "container":
                continue
            ok = accepts(F, dst)
            rec = F.recipes.get(dst.get("recipe"), {})
            want = set(rec.get("ing", {})) if dst["t"] in ("assembling-machine", "furnace") else ok
            # a furnace takes fuel too, but a belt of ore with coal on it stops once the fuel slot is full
            if want and len(set(here) & want) < len(here) and not (len(here) == 1):
                key = (round(b["y"]), tuple(sorted(here)))
                mixed.setdefault(key, []).append((b, ins, dst))
    for (y, items), lst in mixed.items():
        b, ins, dst = lst[0]
        foreign = [i for i in items if i not in (accepts(F, dst) or set()) or (dst["t"] == "furnace" and i in FUELS)]
        R.add(2, "belt", f"belt along y={num(b['y'])} carries a mix ({', '.join(items)}) past {len(lst)} inserters of "
              f"{F.who(dst)}, e.g. at {at(b)}: {', '.join(foreign) or 'one of them'} will pile up in front of the "
              f"inserters and jam them", (b["x"], b["y"]))
    # Loops with no exit (strongly connected belt groups nothing leaves and nothing takes from).
    for comp in cycles(F):
        cs = set(comp)
        leaves = any(o not in cs for u in comp for o in F.out.get(u, ()))
        taken = any(F.pickers.get(u) for u in comp)
        if not leaves and not taken:
            b = F.belts[comp[0]]
            n = sum(sum(F.items_on(F.belts[u]).values()) for u in comp)
            R.add(2, "belt", f"belt loop of {len(comp)} tiles around {at(b)} has no exit and no inserter takes "
                  f"from it ({n} items circling)", (b["x"], b["y"]))
    # Belt groups nothing feeds at all.
    seen, orphans = set(), []
    for u in F.belts:
        if u in seen:
            continue
        comp, q = [], deque([u])
        seen.add(u)
        while q:
            c = q.popleft()
            comp.append(c)
            for o in list(F.out.get(c, ())) + list(F.inp.get(c, ())):
                if o not in seen:
                    seen.add(o)
                    q.append(o)
        if not any(F.feeders.get(c) for c in comp):
            orphans.append(comp)
    if orphans:
        orphans.sort(key=len, reverse=True)
        tiles = sum(len(c) for c in orphans)
        desc = []
        for comp in orphans[:5]:
            xs = [F.belts[c]["x"] for c in comp]
            ys = [F.belts[c]["y"] for c in comp]
            desc.append(f"{len(comp)} tiles x={num(min(xs))}..{num(max(xs))} y={num(min(ys))}..{num(max(ys))}")
        R.add(1, "belt", f"{len(orphans)} belt groups ({tiles} tiles) have no drill or inserter putting anything on them: "
              + "; ".join(desc) + (f" +{len(orphans) - 5} more" if len(orphans) > 5 else ""))
    return dict(ends_plan)


def cycles(F):
    """Strongly connected components of the belt graph that contain a cycle (Tarjan, iterative)."""
    index, low, on, stack, out, n = {}, {}, set(), [], [], 0
    for root in F.belts:
        if root in index:
            continue
        work = [(root, iter(F.out.get(root, ())))]
        index[root] = low[root] = n
        n += 1
        stack.append(root)
        on.add(root)
        while work:
            v, it = work[-1]
            advanced = False
            for w in it:
                if w not in index:
                    index[w] = low[w] = n
                    n += 1
                    stack.append(w)
                    on.add(w)
                    work.append((w, iter(F.out.get(w, ()))))
                    advanced = True
                    break
                if w in on:
                    low[v] = min(low[v], index[w])
            if advanced:
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[v])
            if low[v] == index[v]:
                comp = []
                while True:
                    w = stack.pop()
                    on.discard(w)
                    comp.append(w)
                    if w == v:
                        break
                if len(comp) > 1 or v in F.out.get(v, ()):
                    out.append(comp)
    return out


def check_misc(F, R, plan_tiles):
    s = F.summary
    # Chests.
    for c in F.ents:
        if c["t"] != "container" or not c.get("slots"):
            continue
        used = c["slots"] - c.get("free", 0)
        if used >= c.get("bar", c["slots"]):
            fillers = [i for i in F.givers.get(c["u"], []) if i["t"] == "inserter"]
            from_machine = [i for i in fillers if (F.by_u.get(i.get("pt")) or {}).get("t") in ("assembling-machine", "furnace")]
            if from_machine:
                src = F.by_u[from_machine[0]["pt"]]
                R.add(2, "chest", f"chest at {at(c)} is full ({', '.join(f'{n} {k}' for k, n in as_dict(c.get('inv')).items())}) "
                      f"and it is the only outlet of {F.who(src)}: that machine stops", (c["x"], c["y"]))
            elif not fillers and c.get("bar", c["slots"]) == c["slots"]:
                R.add(1, "chest", f"chest at {at(c)} is full: "
                      + ", ".join(f"{n} {k}" for k, n in sorted(as_dict(c.get("inv")).items(), key=lambda kv: -kv[1])[:4]),
                      (c["x"], c["y"]))
    # Labs and research.
    res = s.get("research") or {}
    labs = [e for e in F.ents if e["t"] == "lab"]
    if labs and not res.get("name"):
        R.add(3, "lab", f"no research is queued: {len(labs)} labs are idle")
    # Turrets.
    dry = [t for t in F.ents if t["t"] == "ammo-turret" and t.get("ammo", 0) == 0]
    lowt = [t for t in F.ents if t["t"] == "ammo-turret" and 0 < t.get("ammo", 0) < 5]
    if dry:
        R.add(3, "enemy", f"{len(dry)} gun turrets have no ammunition: " + listing([(t["x"], t["y"]) for t in dry]),
              (dry[0]["x"], dry[0]["y"]))
    if lowt:
        R.add(2, "enemy", f"{len(lowt)} gun turrets have under 5 magazines: " + listing([(t["x"], t["y"]) for t in lowt]),
              (lowt[0]["x"], lowt[0]["y"]))
    # Damage and enemies.
    hurt = [e for e in F.ents if e.get("hp") is not None and e["hp"] < 0.999 and not e["n"].startswith("crash-site")]
    if hurt:
        hurt.sort(key=lambda e: e["hp"])
        R.add(2 if hurt[0]["hp"] < 0.5 else 1, "loss", f"{len(hurt)} damaged entities, worst: "
              + ", ".join(f"{e['n']} {at(e)} {e['hp'] * 100:.0f}%" for e in hurt[:5]), (hurt[0]["x"], hurt[0]["y"]))
    lost = as_dict(s.get("lost"))
    recent = {k: v[1] for k, v in lost.items() if v[1] > 0}
    hour = {k: v[2] for k, v in lost.items() if v[2] > 0}
    if recent:
        R.add(3, "loss", "the enemy destroyed in the last 10 minutes: " + ", ".join(f"{n} {k}" for k, n in recent.items()))
    elif hour:
        R.add(1, "loss", "the enemy destroyed in the last hour: " + ", ".join(f"{n} {k}" for k, n in hour.items()))
    units = s.get("enemy_units") or []
    if units:
        units.sort(key=lambda u: u[3])
        u = units[0]
        kinds = Counter(x[0] for x in units)
        R.add(3, "enemy", f"{len(units)} enemy units within 40 tiles of our buildings ("
              + ", ".join(f"{n} {k}" for k, n in kinds.most_common(3)) + f"); nearest {u[0]} at ({u[1]},{u[2]}), "
              f"{u[3]} tiles from our buildings around ({num(u[4])},{num(u[5])})", (u[1], u[2]))
    nests = [n for n in (s.get("enemy_nests") or []) if "spawner" in n[0]]
    if nests:
        nests.sort(key=lambda n: n[3])
        n = nests[0]
        R.add(2 if n[3] < 50 else 1, "enemy", f"{len(nests)} enemy spawners within 120 tiles; nearest {n[0]} at ({n[1]},{n[2]}), "
              f"{n[3]} tiles from our buildings around ({num(n[4])},{num(n[5])}); evolution {s.get('evolution', 0) * 100:.1f}%",
              (n[1], n[2]))


# --- stock, flows, research ----------------------------------------------------------------------

def stock_and_history(F, save):
    depots = []
    try:
        depots = json.loads(DEPOTS.read_text())
    except (OSError, ValueError):
        pass
    chest_at = {(c["x"], c["y"]): c for c in F.ents if c["t"] == "container"}
    depot_stock, total, depot_at = Counter(), Counter(), {}
    for c in chest_at.values():
        total.update(as_dict(c.get("inv")))
    for d in depots:
        c = chest_at.get(tuple(d.get("chest", ())))
        if c and d.get("item") and d["item"] != "returns":
            depot_stock[d["item"]] += as_dict(c.get("inv")).get(d["item"], 0)
            depot_at[d["item"]] = [c["x"], c["y"], c.get("slots", 0) - c.get("free", 0), c.get("bar", 0)]
    tick = F.summary.get("tick", 0)
    try:
        hist = json.loads(HISTORY.read_text())
    except (OSError, ValueError):
        hist = []
    if hist and hist[-1]["tick"] > tick:
        hist = []  # another map
    # Trend against a sample 1..15 game minutes old (the oldest such), else the latest one.
    base = None
    for h in hist:
        age = tick - h["tick"]
        if 3600 <= age <= 54000:
            base = h
            break
    if base is None and hist and tick - hist[-1]["tick"] >= 600:
        base = hist[-1]
    trend, dtrend, span = {}, {}, None
    if base:
        span = (tick - base["tick"]) / 3600
        for item in set(total) | set(base["total"]):
            delta = total.get(item, 0) - base["total"].get(item, 0)
            if delta:
                trend[item] = delta / span
        for item in set(depot_stock) | set(base.get("depots", {})):
            delta = depot_stock.get(item, 0) - base.get("depots", {}).get(item, 0)
            if delta:
                dtrend[item] = delta / span
    if save:
        hist.append({"tick": tick, "wall": int(time.time()), "total": dict(total), "depots": dict(depot_stock)})
        HISTORY.write_text(json.dumps(hist[-300:]))
    return {"total": dict(total), "depots": dict(depot_stock), "depot_at": depot_at, "trend_per_min": trend,
            "depot_trend_per_min": dtrend, "trend_span_min": span}


def research_info(F, R):
    res = dict(F.summary.get("research") or {})
    flows = as_dict(F.summary.get("flows"))
    labs = [e for e in F.ents if e["t"] == "lab"]
    res["labs"] = len(labs)
    res["labs_working"] = sum(1 for l in labs if l.get("st") == "working")
    if not res.get("name"):
        return res
    left = (1 - res.get("progress", 0)) * res.get("units", 0)
    res["units_left"] = left
    rate = None
    for pack, amount in as_dict(res.get("packs")).items():
        used = flows.get(pack, [0, 0])[1] / amount
        rate = used if rate is None else min(rate, used)
    res["units_per_min"] = rate or 0
    res["eta_min"] = left / rate if rate else None
    best = len(labs) * 60 / res.get("unit_seconds", 60) * (1 + res.get("lab_speed", 0))
    res["eta_min_if_all_labs_ran"] = left / best if best else None
    if not rate:
        short = []
        for pack in as_dict(res.get("packs")):
            made = flows.get(pack, [0, 0, 0, 0])
            if made[0] == 0:
                short.append(f"{pack} (made {made[2]:.1f}/min over 10 min, 0 in the last minute)")
        R.add(3, "lab", f"research {res['name']} is stalled at {res.get('progress', 0) * 100:.0f}%: no science packs were "
              f"consumed in the last minute; {res['labs_working']} of {len(labs)} labs working"
              + (f"; not being made: {', '.join(short)}" if short else ""))
    return res


# --- output --------------------------------------------------------------------------------------

def diagnose(save=True):
    t0 = time.time()
    summary, ents, recipes = fetch()
    F = Factory(summary, ents, recipes)
    R = Report()
    try:
        state = json.loads(STATE.read_text())
    except (OSError, ValueError):
        state = {}
    if state.get("tick", 0) > summary.get("tick", 0):
        state = {}
    plans = load_plans(F)
    plan_info, plan_tiles, standing_now = check_plans(F, plans, R, state)
    power = check_power(F, R, plans)
    check_rows(F, R, plan_tiles)
    ins_wait = check_inserters(F, R, plan_tiles)
    belt_wait = check_belts(F, R, plan_tiles)
    check_misc(F, R, plan_tiles)
    research = research_info(F, R)
    stock = stock_and_history(F, save)
    # A depot chest that is still filling takes its share of a lane away from the rows.
    hungry = defaultdict(list)
    for row in F.rows:
        for c in row["causes"]:
            if c["kind"] in ("thin", "dry") and row["name"] not in hungry[c["what"]]:
                hungry[c["what"]].append(row["name"])
    for item, names in hungry.items():
        rate = stock["depot_trend_per_min"].get(item, 0)
        if rate > 1 and item in stock["depot_at"]:
            x, y, used, bar = stock["depot_at"][item]
            made = as_dict(summary.get("flows")).get(item, [0])[0]
            R.add(2, "stock", f"the {item} depot chest at {at(x, y)} is taking {rate:.0f}/min"
                  + (f" of the {made:.0f}/min made" if made else "") + f" while {', '.join(names)} starve for it "
                  f"(it stops at {bar} stacks, now {used}): the lane fills the chest before it feeds the rows", (x, y))
    # Entities that stood at the last run and are gone (whatever plan they belong to).
    prev_units = state.get("units", {})
    planned_gone = set()
    gone = [v for u, v in prev_units.items() if int(u) not in F.by_u]
    if gone and prev_units:
        kinds = Counter(g[0] for g in gone)
        R.add(1, "loss", f"{len(gone)} entities that stood at the last run are gone (destroyed, scrapped or replaced): "
              + ", ".join(f"{n} {k}" for k, n in kinds.most_common(5)) + "; e.g. " + listing([(g[1], g[2]) for g in gone], 5),
              (gone[0][1], gone[0][2]))
    for p in plan_info:
        p["inserters_waiting"] = ins_wait.get(p["name"], 0)
        p["belts_waiting"] = belt_wait.get(p["name"], 0)
    if save:
        STATE.write_text(json.dumps({"tick": summary.get("tick", 0), "plans": standing_now,
                                     "units": {str(u): [e["n"], e["x"], e["y"]] for u, e in F.by_u.items()}}))
    rows = [{"title": F.row_title(r), "kind": r["kind"], "what": r["what"], "y": r["y"], "x1": r["x1"], "x2": r["x2"],
             "machines": len(r["machines"]), "state": r.get("state", {}), "waits": r.get("waits", {}),
             "causes": r["causes"]} for r in F.rows]
    return F, {"tick": summary.get("tick"), "entities": len(ents), "seconds": round(time.time() - t0, 2),
               "problems": R.sorted(), "rows": rows, "power": power, "research": research, "stock": stock,
               "flows": as_dict(summary.get("flows")), "plans": plan_info}


def clock(ticks):
    m = int(ticks // 3600)
    return f"{m // 60}h{m % 60:02d}m"


def print_report(F, d, everything=False):
    print(f"factory doctor - game time {clock(d['tick'])} (tick {d['tick']}), {d['entities']} entities, "
          f"read in {d['seconds']} s")
    probs = d["problems"]
    counts = Counter(p["sev"] for p in probs)
    print(f"\nPROBLEMS, worst first ({counts[3]} stopping, {counts[2]} limiting, {counts[1]} notes)")
    shown = probs if everything else [p for p in probs if p["sev"] >= 2][:40]
    for p in shown:
        print(f" {'!' * p['sev']:<3} [{p['cat']}] {p['text']}")
    if not everything:
        notes = [p for p in probs if p["sev"] == 1]
        hidden = len(probs) - len(shown) - len(notes)
        for p in notes[:8]:
            print(f" !   [{p['cat']}] {p['text'] if len(p['text']) < 230 else p['text'][:227] + '...'}")
        if hidden > 0 or len(notes) > 8:
            print(f"     ... {max(hidden, 0) + max(len(notes) - 8, 0)} more (bin/doctor --all)")
    if not probs:
        print("     nothing found")

    print("\nROWS (what each line of machines is doing)")
    for r in d["rows"]:
        st = r["state"]
        order = ["working", "starved", "blocked"]
        keys = [k for k in order if st.get(k)] + sorted(k for k in st if k not in order)
        waits = "; ".join(f"{k} x{n}" for k, n in r["waits"].items())
        print(f"  {r['title']:<58} " + ", ".join(f"{st[k]} {k}" for k in keys) + (f"  [waits for {waits}]" if waits else ""))

    print("\nPOWER")
    for n in d["power"]:
        if not n["generators"] and not n["users"] and n["poles"] < 2:
            continue
        cap = n.get("boiler_limited_w", n["capacity_w"])
        print(f"  network {n['id']}: {n['made_w'] / 1e6:.2f} MW made / {cap / 1e6:.1f} MW capacity"
              f" ({n['made_w'] / cap * 100:.0f}%)" if cap else f"  network {n['id']}: no generator", end="")
        print(f", {n['generators']} engines, {n['users']} consumers, {n['poles']} poles, "
              f"{n['if_all_ran_w'] / 1e6:.1f} MW if everything ran")

    print("\nITEMS per minute (last minute; 10-minute average in brackets) and stock in chests")
    print(f"  {'item':<26}{'made':>8}{'used':>8}{'(made':>9}{'used)':>8}{'depot':>8}{'chests':>8}  trend")
    flows, stock = d["flows"], d["stock"]
    span = stock["trend_span_min"]
    names = [k for k in KEY_ITEMS if k in flows or k in stock["total"]]
    names += sorted(k for k in stock["depots"] if k not in names)
    for k in names:
        f = flows.get(k, [0, 0, 0, 0])
        tr = stock["trend_per_min"].get(k)
        trend = "first run" if span is None else "steady" if not tr else f"{tr:+.1f}/min " + ("rising" if tr > 0 else "FALLING")
        dep = stock["depots"].get(k)
        print(f"  {k:<26}{f[0]:>8.1f}{f[1]:>8.1f}{'(' + format(f[2], '.1f'):>9}{format(f[3], '.1f') + ')':>8}"
              f"{dep if dep is not None else '-':>8}{stock['total'].get(k, 0):>8}  {trend}")
    if span is not None:
        print(f"  (trend: chest stock against the run {span:.1f} game minutes ago)")

    res = d["research"]
    print("\nRESEARCH")
    if res.get("name"):
        eta = res.get("eta_min")
        best = res.get("eta_min_if_all_labs_ran")
        print(f"  {res['name']} {res.get('progress', 0) * 100:.0f}%, {res.get('units_left', 0):.0f} units left; "
              f"{res['labs_working']} of {res['labs']} labs working; "
              + (f"at the last minute's rate ({res['units_per_min']:.1f} units/min) done in {eta:.0f} min"
                 if eta else "no packs consumed in the last minute: no ETA")
              + (f"; with all labs fed: {best:.0f} min" if best else ""))
        print(f"  queue: {', '.join(res.get('queue') or [])}")
    else:
        print("  nothing queued")

    print("\nPLANS")
    for p in d["plans"]:
        left = p["total"] - p["standing"]
        if left == 0:
            line = f"complete ({p['total']})"
        else:
            line = f"not built yet ({p['standing']} of {p['total']} stand)"
            if left <= 12:
                line += ": missing " + ", ".join(f"{m[0]} {at(m[1], m[2])}" + (f" [a {m[3]} stands there]" if m[3] else "")
                                                 for m in p["missing"])
            else:
                kinds = Counter(m[0] for m in p["missing"])
                line += ": missing " + ", ".join(f"{n} {k}" for k, n in kinds.most_common(4))
            waiting = p["inserters_waiting"] + p["belts_waiting"]
            if waiting:
                line += f"; {waiting} standing belts/inserters wait for those"
        if p["wrong"]:
            line += f"; {p['wrong']} stand the wrong way (see problems)"
        print(f"  {p['name']:<20} {line}")


# --- bin/doctor row Y ------------------------------------------------------------------------------

def row_dump(y, x1=None, x2=None):
    if y <= BUS_TOP + 10:
        k = (BUS_TOP + 9 - y) // BUS_BAND
        top = BUS_TOP - BUS_BAND * int(k)
        y1, y2 = top - 2, top + 10
        title = f"bus band {int(k) + 1} (rows y={top}..{top + 8}, band y={y1}..{y2 - 1})"
    else:
        y1, y2 = y - 5, y + 6
        title = f"rows y={y1}..{y2 - 1}"
    if x1 is not None and x1 > x2:
        x1, x2 = x2, x1
    lo, hi = (x1, x2) if x1 is not None else (-10 ** 6, 10 ** 6)
    summary, ents, recipes = fetch((lo - 12, hi + 12, y1 - 12, y2 + 12))  # a margin, so that targets are known
    F = Factory(summary, ents, recipes)
    inside = lambda e: y1 <= e["y"] < y2 and lo <= e["x"] <= hi
    print(f"{title}, game time {clock(summary['tick'])}")
    bag = lambda d: ", ".join(f"{n} {k}" for k, n in as_dict(d).items()) or "-"

    print("\nMACHINES (west to east)")
    for e in sorted((e for e in ents if inside(e) and e["t"] in ("assembling-machine", "furnace", "lab", "mining-drill",
                                                                  "container", "boiler", "generator", "ammo-turret")),
                    key=lambda e: (e["y"], e["x"])):
        line = f"  {e['n']:<22}{at(e):<16}{(e.get('st') or '?'):<26}"
        if e["t"] in ("assembling-machine", "furnace"):
            line += f"{e.get('recipe') or 'no recipe'}: in [{bag(e.get('inp'))}] out [{bag(e.get('outp'))}] made {e.get('done', 0)}"
            if "fuel" in e:
                line += f" fuel [{bag(e.get('fuel'))}]"
        elif e["t"] == "lab":
            line += f"packs [{bag(e.get('inp'))}]"
        elif e["t"] == "container":
            line += f"[{bag(e.get('inv'))}] {e.get('slots', 0) - e.get('free', 0)}/{e.get('bar', 0)} stacks"
        elif e["t"] == "mining-drill":
            line += f"{e.get('ore')}: {e.get('left', 0)} left"
        elif e["t"] == "ammo-turret":
            line += f"{e.get('ammo', 0)} magazines"
        if e.get("conn") is False:
            line += "  NOT IN A NETWORK"
        print(line)

    print("\nINSERTERS (from -> to)")
    for e in sorted((e for e in ents if inside(e) and e["t"] == "inserter"), key=lambda e: (e["y"], e["x"])):
        src, dst = F.by_u.get(e.get("pt")), F.by_u.get(e.get("dt"))
        name = lambda o, pos: f"{o['n']} {at(o)}" if o else f"NOTHING {at(*pos)}"
        extra = ""
        if src and src["t"] in BELTS:
            extra = f"  belt has [{bag(F.items_on(src))}]"
        print(f"  {e['n']:<22}{at(e):<16}{(e.get('st') or '?'):<34}{name(src, e['pu'])} -> {name(dst, e['dp'])}"
              + (f"  holding {e['held']}" if e.get("held") else "") + extra
              + ("  NOT IN A NETWORK" if e.get("conn") is False else ""))

    print("\nBELTS (each run from its first tile to its last, items per tile 0-8, '.' = empty)")
    belts = {u: b for u, b in F.belts.items() if inside(b)}
    starts = []
    for u, b in belts.items():
        ins = [i for i in F.inp.get(u, []) if i in belts]
        straight = len(ins) == 1 and F.belts[ins[0]].get("d", 0) == b.get("d", 0) and b["t"] == "transport-belt" \
            and F.belts[ins[0]]["t"] == "transport-belt" and len(F.out.get(ins[0], [])) == 1
        if not straight:
            starts.append(u)
    for u in sorted(starts, key=lambda u: (belts[u]["y"], belts[u]["x"])):
        run, cur = [belts[u]], u
        while True:
            outs = [o for o in F.out.get(cur, []) if o in belts]
            if len(outs) != 1 or outs[0] in starts:
                break
            cur = outs[0]
            run.append(belts[cur])
        a, b = run[0], run[-1]
        items = Counter()
        for t in run:
            items.update(F.items_on(t))
        strip = "".join(str(min(9, n)) if n else "." for n in (sum(F.items_on(t).values()) for t in run))
        kind = a["n"] if a["t"] != "transport-belt" else "belt"
        if a["t"] == "underground-belt":
            kind = f"underground {a.get('ug')}" + ("" if a.get("pair") else " (NO PAIR)")
        nxt = F.out.get(run[-1]["u"], [])
        to = ", ".join(f"{F.belts[o]['n']} {at(F.belts[o])}" for o in nxt) or "END"
        src = len(F.inp.get(u, []))
        print(f"  {kind:<18}{at(a):>14} -> {at(b):<14}{DNAME.get(a.get('d', 0)):<6}{len(run):>3} tiles  "
              f"[{strip}]  {bag(items)}  -> {to}" + ("" if src or F.feeders.get(u) else "  (nothing enters)"))

    print("\nPOLES")
    nets = Counter(e.get("en") for e in ents if inside(e) and e["t"] == "electric-pole")
    print("  " + (", ".join(f"{n} poles on network {k}" for k, n in nets.items()) or "none"))


def main():
    args = sys.argv[1:]
    save = "--no-save" not in args
    args = [a for a in args if a != "--no-save"]
    if args and args[0] in ("-h", "--help"):
        sys.exit(__doc__)
    if args and args[0] == "row":
        try:
            nums = [int(float(a)) for a in args[1:]]
        except ValueError:
            sys.exit("usage: bin/doctor row Y [X1 X2]")
        if len(nums) not in (1, 3):
            sys.exit("usage: bin/doctor row Y [X1 X2]")
        return row_dump(*nums)
    F, d = diagnose(save)
    if "--json" in args:
        print(json.dumps(d, indent=1))
    else:
        print_report(F, d, "--all" in args)
