"""Do the plans connect? One model of every plan file laid over each other, and the checks
that no single generator can make about its neighbours (docs/roadmap.md).

  bin/integrate check [-v]      everything below; exit status 1 when something is open
  bin/integrate flow            belts: heads nothing feeds, machines missing an ingredient, dead ends
  bin/integrate links           the declared handovers of config/interfaces.json against the plans
  bin/integrate lanes           supply and demand of every shared lane, per stage
  bin/integrate chests          chests and turrets that are filled once (`put`) or by hand
  bin/integrate power           islands of poles that reach no standing pole; who powers whom
  bin/integrate graph           plan-graph.json against what the plans really take from each other
  bin/integrate at X Y          what stands on a tile in which plan, what the belt carries
  bin/integrate ends PLAN       belt heads and tails of one plan (to write a ledger entry)

Offline: reads plans/, config/, runtime/world.db and the prototype cache. The model: belts pass
their items on (both sides alike), inserters move what the thing in front of them takes,
machines give their recipe's products, furnaces smelt what arrives, drills give the ore under
them. Later versions win (`replaces`); `"replace": true` entities stand over what they replace.
Rates are declared numbers (config/interfaces.json), added up per lane; they are not simulated.
"""
import json
import math
import sys
from collections import Counter, defaultdict

from . import layout, oil
from .oil import PROTOS, footprint
from .paths import ROOT

PLANS = ROOT / "plans"
LEDGER = ROOT / "config" / "interfaces.json"
GRAPH = ROOT / "config" / "plan-graph.json"
SMELT = {"iron-ore": "iron-plate", "copper-ore": "copper-plate", "iron-plate": "steel-plate", "stone": "stone-brick"}
FUEL = {"coal", "wood", "solid-fuel"}
VEC = layout.STEP
LONG = "long-handed-inserter"
BELT_MAX = 900          # items a minute on a yellow belt, 450 a side
STANDING = "(standing)"
PACKS = {"automation-science-pack", "logistic-science-pack", "chemical-science-pack", "military-science-pack",
         "production-science-pack", "utility-science-pack", "space-science-pack"}


def ledger():
    return json.loads(LEDGER.read_text(encoding="utf-8")) if LEDGER.exists() else {}


def ignored(name, led=None):
    """Drafts and families of other generators the ledger leaves out (prefixes or names)."""
    led = ledger() if led is None else led
    return any(name == i or (i.endswith("-") and name.startswith(i)) for i in led.get("ignore", []))


def scope(extra=()):
    """The plans that count: every plan file the ledger does not ignore, later versions in
    place of the plans they replace."""
    led = ledger()
    names = [q.stem for q in sorted(PLANS.glob("*.json")) if not ignored(q.stem, led)]
    names += [n for n in extra if n not in names]
    gone = set()
    for n in names:
        gone.update(json.loads((PLANS / f"{n}.json").read_text(encoding="utf-8")).get("replaces", []))
    return [n for n in names if n not in gone]


def kind(e):
    p = PROTOS.entity(e["item"])
    return p["type"] if p else None


class Model:
    """All entities of the named plans on one grid, and what flows where."""

    def __init__(self, names=None, inlets=None):
        from .world import World
        self.names = list(names or scope())
        self.world = World()
        raw = oil.load(self.names)
        # Belt tiers (fast, express, turbo) carry items the same way: the model knows them by the
        # base name; an underground keeps its own reach.
        mapped = []
        for plan, e in raw:
            b = layout.base(e["item"])
            if b != e["item"] and b in ("transport-belt", "underground-belt", "splitter"):
                e = {**e, "item": b, "reach": layout.UG_REACH.get(e["item"], 5)}
            mapped.append((plan, e))
        raw = mapped
        PROTOS.need({e["item"] for _, e in raw}, {e["recipe"] for _, e in raw if e.get("recipe")})
        # One entity a tile: the same belt or pole laid by two plans is one thing with two
        # owners; a `replace` entity stands instead of what is under it.
        self.ents, self.owner, self.owners = [], [], defaultdict(set)
        spot = {}
        for plan, e in sorted(raw, key=lambda pe: bool(pe[1].get("replace"))):
            key = (e["item"], e["x"], e["y"])
            cells = footprint(e)
            under = {spot[c] for c in cells if c in spot}
            if under and all(self._same(self.ents[m], e) for m in under):
                for m in under:
                    self.owners[m].add(plan)
                continue
            if e.get("replace"):
                for m in under:
                    self.ents[m] = None
            n = len(self.ents)
            self.ents.append(e)
            self.owner.append(plan)
            self.owners[n].add(plan)
            for c in cells:
                spot[c] = n
        self._standing(spot)
        self.at, self.belts, self.clash = {}, {}, []
        for n, e in enumerate(self.ents):
            if e is None:
                continue
            k = kind(e)
            for t in footprint(e):
                if e["item"] in layout.BELTS:
                    if t in self.belts and self.belts[t] != n:
                        self.clash.append((t, self.belts[t], n))
                    self.belts[t] = n
                elif k not in ("electric-pole", "pipe", "pipe-to-ground"):
                    self.at[t] = n
        self.inlets = dict(inlets or {})
        self._flow()

    def _standing(self, spot):
        """What stands in the game on no plan's tile (hand-built joins, old chests): belts,
        inserters, chests and machines from the local map, owned by STANDING."""
        db = self.world.db
        recipes = {(x, y): r for x, y, r in db.execute("select x, y, recipe from machine where recipe is not null")}
        rows = db.execute("select name, type, x, y, dir from entity where force = 'player' and type in "
                          "('transport-belt', 'underground-belt', 'splitter', 'inserter', 'container', 'furnace', "
                          "'assembling-machine', 'mining-drill', 'lab', 'boiler')").fetchall()
        PROTOS.need({r[0] for r in rows})
        added = []
        for name, typ, x, y, d in rows:
            e = {"item": name, "x": x, "y": y, "dir": oil.DIRS[(d or 0) // 4 % 4]}
            if typ in ("transport-belt", "underground-belt", "splitter"):
                e = {**e, "item": typ, "reach": layout.UG_REACH.get(name, 5)}
            if typ == "inserter":
                e["drop"] = layout.OPPOSITE[e.pop("dir")]
            if (x, y) in recipes:
                e["recipe"] = recipes[(x, y)]
            cells = footprint(e)
            if any(c in spot for c in cells):
                continue
            n = len(self.ents)
            self.ents.append(e)
            self.owner.append(STANDING)
            self.owners[n].add(STANDING)
            for c in cells:
                spot[c] = n
            if typ == "underground-belt":
                added.append(n)
        # The map does not say which end an underground belt is: the one with a partner ahead
        # is the entrance.
        for n in added:
            e = self.ents[n]
            dx, dy = VEC[e["dir"]]
            t = (math.floor(e["x"]), math.floor(e["y"]))
            ahead = next((spot[(t[0] + dx * k, t[1] + dy * k)] for k in range(1, e.get("reach", 5) + 1)
                          if (t[0] + dx * k, t[1] + dy * k) in spot
                          and self.ents[spot[(t[0] + dx * k, t[1] + dy * k)]]["item"] == "underground-belt"), None)
            e["ug"] = "input" if ahead is not None and self.ents[ahead].get("dir") == e["dir"] and self.ents[ahead].get("ug") != "input" else "output"

    @staticmethod
    def _same(a, b):
        return a is not None and a["item"] == b["item"] and (a["x"], a["y"]) == (b["x"], b["y"]) and (
            a["item"] not in layout.BELTS or (a.get("dir", "north"), a.get("ug")) == (b.get("dir", "north"), b.get("ug")))

    # --- belts ---------------------------------------------------------------------------
    def outs(self, t):
        e = self.ents[self.belts[t]]
        d = e.get("dir", "north")
        dx, dy = VEC[d]
        if e["item"] == "underground-belt" and e.get("ug") == "input":
            for k in range(1, e.get("reach", 5) + 1):
                u = (t[0] + dx * k, t[1] + dy * k)
                if u in self.belts:
                    o = self.ents[self.belts[u]]
                    if o["item"] == "underground-belt" and o.get("dir", "north") == d:
                        return [u] if o.get("ug") == "output" else []
            return []
        if e["item"] == "splitter":
            return [(u[0] + dx, u[1] + dy) for u in footprint(e)]
        return [(t[0] + dx, t[1] + dy)]

    def accepts(self, t, frm):
        if t not in self.belts:
            return False
        e = self.ents[self.belts[t]]
        d = e.get("dir", "north")
        came = (t[0] - frm[0], t[1] - frm[1])
        far = abs(came[0]) + abs(came[1]) > 1
        if e["item"] == "transport-belt":
            return far or came != (-VEC[d][0], -VEC[d][1])
        if e["item"] == "underground-belt" and e.get("ug") == "output":
            return far                       # only from its partner
        if e["item"] == "underground-belt":
            return not far and came != (-VEC[d][0], -VEC[d][1])   # from behind or from the side
        return came == VEC[d]                # a splitter: from behind

    def _flow(self):
        ents, belts, at = self.ents, self.belts, self.at
        self.nxt = {}
        for t in belts:
            e = ents[belts[t]]
            if e["item"] == "splitter":   # either input reaches both outputs
                dx, dy = VEC[e.get("dir", "north")]
                self.nxt[t] = [(u[0] + dx, u[1] + dy) for u in footprint(e) if self.accepts((u[0] + dx, u[1] + dy), u)]
            else:
                self.nxt[t] = [o for o in self.outs(t) if self.accepts(o, t)]
        self.prev = defaultdict(list)
        for t, os_ in self.nxt.items():
            for o in os_:
                self.prev[o].append(t)
        self.items = items = defaultdict(set)
        for t, item in self.inlets.items():
            items[t].add(item)
        self.grabs, self.drops = defaultdict(list), defaultdict(list)
        self.inserters, self.loose = [], []
        self.drill_on = defaultdict(list)
        for n, e in enumerate(ents):
            if e is None:
                continue
            k = kind(e)
            if k == "inserter":
                reach = 2 if e["item"] == LONG else 1
                dx, dy = VEC[e.get("drop", "north")]
                t = (math.floor(e["x"]), math.floor(e["y"]))
                src, dst = (t[0] - dx * reach, t[1] - dy * reach), (t[0] + dx * reach, t[1] + dy * reach)
                for end, word in ((src, "pick from"), (dst, "drop to")):
                    if end not in belts and end not in at:
                        self.loose.append((n, word, end))
                self.inserters.append((n, src, dst))
                self.grabs[src].append(n)
                self.drops[dst].append(n)
            elif k == "mining-drill" and e["item"] != "pumpjack":
                dx, dy = VEC[e.get("dir", "north")]
                cx, cy = math.floor(e["x"]), math.floor(e["y"])
                t = (cx + 2 * dx, cy + 2 * dy)
                ore = Counter(self.world.ore.get((cx + i, cy + j), ("",))[0] for i in range(-2, 3) for j in range(-2, 3))
                ore.pop("", None)
                ore.pop("crude-oil", None)
                if ore:
                    target = t if t in belts else at.get(t)
                    if target is not None:
                        items[target].add(ore.most_common(1)[0][0])
                        self.drill_on[target].append(n)
                    else:
                        self.loose.append((n, "drop to", t))
            elif k == "container":
                items[n].update((e.get("put") or {}).keys())
                if e.get("holds"):
                    items[n].add(e["holds"])
            elif e["item"] == "cargo-landing-pad":
                items[n].add("space-science-pack")
        self.wants = {}
        for n, e in enumerate(ents):
            if e is None:
                continue
            recipe = "rocket-part" if e["item"] == "rocket-silo" else e.get("recipe")
            if recipe:
                r = PROTOS.recipe(recipe)
                if not r:
                    continue
                self.wants[n] = {i[1] for i in r["ingredients"] if i[0] == "item"}
                items[n].update(i[1] for i in r["products"] if i[0] == "item")
        self.got = got = defaultdict(set)
        tile_of = lambda t: t if t in belts else at.get(t)
        for _ in range(3000):
            changed = False
            for t, os_ in self.nxt.items():
                if items[t]:
                    for o in os_:
                        if not items[t] <= items[o]:
                            items[o] |= items[t]
                            changed = True
            for n, src, dst in self.inserters:
                s = tile_of(src)
                have = items[s] if s is not None else set()
                if not have:
                    continue
                if dst in belts:
                    key, take = dst, have
                elif dst in at:
                    key = at[dst]
                    k = kind(ents[key])
                    if key in self.wants:
                        take = have & self.wants[key]
                        if not take <= got[key]:
                            got[key] |= take
                            changed = True
                        continue
                    if k == "furnace":
                        fuel = have & FUEL
                        if fuel and not fuel <= got[key]:
                            got[key] |= fuel
                            changed = True
                        take = {SMELT[i] for i in have if i in SMELT}
                        if take:
                            got[key] |= {i for i in have if i in SMELT}
                    elif k == "lab":
                        take = have & PACKS
                        if not take <= got[key]:
                            got[key] |= take
                            changed = True
                        continue
                    elif k in ("boiler", "ammo-turret"):
                        if not have <= got[key]:
                            got[key] |= have
                            changed = True
                        continue
                    else:
                        take = have
                else:
                    continue
                if not take <= items[key]:
                    items[key] |= take
                    changed = True
            if not changed:
                break

    # --- questions -----------------------------------------------------------------------
    def who(self, n):
        return "+".join(sorted(self.owners[n]))

    def chain(self, t):
        """Belt tiles downstream of t."""
        seen, todo = set(), [t]
        while todo:
            u = todo.pop()
            if u in seen:
                continue
            seen.add(u)
            todo += self.nxt[u]
        return seen

    def heads(self):
        """Belt tiles no belt flows into."""
        return [t for t in sorted(self.belts) if not self.prev[t]]

    def flow_problems(self):
        """[(plan, text)]"""
        out = []
        ents, belts = self.ents, self.belts
        for t, a, b in self.clash:
            out.append((self.owner[b], f"belt at {t} is laid two ways: {ents[a].get('dir', 'north')} in {self.who(a)}, "
                                       f"{ents[b].get('dir', 'north')} in {self.who(b)}"))
        for n, word, end in self.loose:
            e = ents[n]
            out.append((self.owner[n], f"{e['item']} at ({e['x']}, {e['y']}): nothing to {word} at {end}"))
        short = defaultdict(list)
        for n, need in self.wants.items():
            missing = need - self.got[n]
            if missing:
                e = ents[n]
                short[(self.owner[n], f"{e['item']} ({e.get('recipe', 'rocket-part')})", f"gets no {', '.join(sorted(missing))}")].append((e["x"], e["y"]))
        for n, e in enumerate(ents):
            if e is None:
                continue
            k = kind(e)
            if k == "furnace":
                if not self.items[n]:
                    short[(self.owner[n], e["item"], "gets nothing to smelt")].append((e["x"], e["y"]))
                elif e["item"] in ("stone-furnace", "steel-furnace") and not self.got[n] & FUEL:
                    short[(self.owner[n], e["item"], "gets no fuel")].append((e["x"], e["y"]))
            elif k == "boiler" and not self.got[n] & FUEL:
                short[(self.owner[n], e["item"], "gets no fuel")].append((e["x"], e["y"]))
        for (plan, what, text), spots in short.items():
            out.append((plan, f"{len(spots)} x {what} {text} (first at {min(spots)})"))
        done = set()
        for t in self.heads():
            seen = self.chain(t)
            ends = [u for u in seen if not self.nxt[u]]
            if not any(self.items[u] for u in seen):
                out.append((self.owner[belts[t]], f"belt from {t} ({len(seen)} tiles, ends {sorted(ends)[:2]}): nothing is ever put on it"))
            elif not self.items[t] and not any(u in self.drops or u in self.drill_on for u in list(seen)[:0]):
                pass
            for u in ends:
                if u in done:
                    continue
                done.add(u)
                e = ents[belts[u]]
                if e["item"] == "underground-belt" and e.get("ug") == "input":
                    out.append((self.owner[belts[u]], f"underground belt at {u} has no exit"))
                    continue
                # A dead end is fine when something takes from the belt on its last stretch.
                back, v, taken = 0, u, False
                while v is not None and back < 400:
                    if v in self.grabs:
                        taken = True
                        break
                    ps = self.prev[v]
                    v = ps[0] if ps else None
                    back += 1
                if not taken and self.items[u]:
                    out.append((self.owner[belts[u]], f"belt ends at {u} carrying {', '.join(sorted(self.items[u]))}: "
                                                      f"nothing takes from it and it joins nothing"))
        for t in belts:
            if len(self.items[t]) > 2 and not self.prev[t]:
                out.append((self.owner[belts[t]], f"belt at {t} carries {sorted(self.items[t])}"))
        return out

    def mixed(self):
        """Belt runs that carry more than two items (two sides is all a belt has)."""
        bad = defaultdict(list)
        for t in self.belts:
            if len(self.items[t]) > 2:
                bad[(self.owner[self.belts[t]], tuple(sorted(self.items[t])))].append(t)
        return bad

    def hand_fed(self):
        """Containers something takes from that nothing fills, and one-off `put`s:
        [(plan, kind, text)] with kind 'ammo' or 'supply'."""
        out = []
        for n, e in enumerate(self.ents):
            if e is None:
                continue
            k = kind(e)
            tiles = footprint(e)
            filled = any(t in self.drops for t in tiles) or n in self.drill_on
            taken = any(t in self.grabs for t in tiles)
            put = e.get("put") or {}
            where = f"{e['item']} at ({math.floor(e['x'])},{math.floor(e['y'])})"
            if k == "ammo-turret":
                if put and not filled:
                    out.append((self.owner[n], "ammo", f"{where}: {put} once, no inserter refills it"))
            elif k == "container":
                ammo = any("magazine" in i for i in put)
                if taken and not filled:
                    out.append((self.owner[n], "ammo" if ammo else "supply",
                                f"{where}: {put or sorted(self.items[n]) or 'empty'}; inserters take from it, nothing refills it"))
                elif put and not filled:
                    out.append((self.owner[n], "ammo" if ammo else "supply", f"{where}: {put} once, nothing refills it"))
        return out

    def labs(self):
        """How many labs get each pack."""
        got = Counter()
        n_labs = 0
        for n, e in enumerate(self.ents):
            if e is not None and kind(e) == "lab":
                n_labs += 1
                for p in self.got[n]:
                    got[p] += 1
        return n_labs, got

    # --- power ---------------------------------------------------------------------------
    def power(self):
        """(islands, feeds): islands are groups of plan poles that reach no standing pole,
        feeds[plan] = the plans whose poles carry its power from the standing network."""
        standing = oil.world_poles(self.world)
        poles = [(e["x"], e["y"], PROTOS.entity(e["item"])["wire"], n) for n, e in enumerate(self.ents)
                 if e is not None and kind(e) == "electric-pole"]
        nodes = poles + [(x, y, w, None) for x, y, w in standing]
        grid = defaultdict(list)
        for i, nd in enumerate(nodes):
            grid[(int(nd[0] // 32), int(nd[1] // 32))].append(i)
        adj = defaultdict(list)
        for i, a in enumerate(nodes):
            cx, cy = int(a[0] // 32), int(a[1] // 32)
            for gx in (cx - 1, cx, cx + 1):
                for gy in (cy - 1, cy, cy + 1):
                    for j in grid[(gx, gy)]:
                        if j > i and math.dist(a[:2], nodes[j][:2]) <= min(a[2], nodes[j][2]):
                            adj[i].append(j)
                            adj[j].append(i)
        # Breadth first from the standing poles: the path tells which plans a plan hangs on.
        via = {i: frozenset() for i, nd in enumerate(nodes) if nd[3] is None}
        todo = list(via)
        while todo:
            nxt_ = []
            for i in todo:
                for j in adj[i]:
                    if j not in via:
                        via[j] = via[i] | {self.owner[nodes[j][3]]} if not (self.owners[nodes[j][3]] & via[i]) else via[i]
                        nxt_.append(j)
            todo = nxt_
        islands = defaultdict(list)
        feeds = defaultdict(set)
        for i, nd in enumerate(nodes):
            if nd[3] is None:
                continue
            if i not in via:
                islands[self.owner[nd[3]]].append((nd[0], nd[1]))
            else:
                for plan in self.owners[nd[3]]:
                    feeds[plan] |= via[i] - self.owners[nd[3]]
        # A plan hangs on another one when none of its poles has power without the other's.
        reach0 = set(via)
        mine = defaultdict(list)
        for i, nd in enumerate(nodes):
            if nd[3] is not None:
                for plan in self.owners[nd[3]]:
                    mine[plan].append(i)
        need = defaultdict(set)
        for q in mine:
            if q == STANDING:
                continue
            cut = {i for i in mine[q] if self.owners[nodes[i][3]] == {q}}
            seen = {i for i, nd in enumerate(nodes) if nd[3] is None}
            todo = list(seen)
            while todo:
                i = todo.pop()
                for j in adj[i]:
                    if j not in seen and j not in cut:
                        seen.add(j)
                        todo.append(j)
            for plan, ps in mine.items():
                # More than half of its poles dark: a pole or two shared at an edge is not a need.
                dark = sum(i in reach0 and i not in seen for i in ps)
                if plan != q and dark * 2 > sum(i in reach0 for i in ps):
                    need[plan].add(q)
        return islands, need

    def unpowered(self):
        """Electric entities in no pole's supply area: [(plan, text)]."""
        poles = [(e["x"], e["y"], PROTOS.entity(e["item"])["supply"]) for e in self.ents
                 if e is not None and kind(e) == "electric-pole"]
        for name, x, y in self.world.db.execute("select name, x, y from entity where type = 'electric-pole'"):
            p = PROTOS.entity(name)
            poles.append((x, y, p["supply"] if p else 2.5))
        grid = defaultdict(list)
        for x, y, s in poles:
            grid[(int(x // 16), int(y // 16))].append((x, y, s))
        out = []
        for n, e in enumerate(self.ents):
            if e is None:
                continue
            p = PROTOS.entity(e["item"])
            if not p or not p["electric"] or p["type"] == "electric-pole":
                continue
            x1, y1, x2, y2 = e["x"] + p["box"][0], e["y"] + p["box"][1], e["x"] + p["box"][2], e["y"] + p["box"][3]
            if e.get("dir") in ("east", "west"):
                x1, y1, x2, y2 = e["x"] - p["box"][3], e["y"] + p["box"][0], e["x"] - p["box"][1], e["y"] + p["box"][2]
            cx, cy = int(e["x"] // 16), int(e["y"] // 16)
            if not any(x1 < px + s and x2 > px - s and y1 < py + s and y2 > py - s
                       for gx in (cx - 1, cx, cx + 1) for gy in (cy - 1, cy, cy + 1) for px, py, s in grid[(gx, gy)]):
                out.append((self.owner[n], f"{e['item']} at ({e['x']}, {e['y']}) is in no pole's supply area"))
        return out

    # --- fluids --------------------------------------------------------------------------
    def fluids(self):
        """Fluid networks of everything: (nets, problems, tile -> net index)."""
        live = [e for e in self.ents if e is not None]
        index = [n for n, e in enumerate(self.ents) if e is not None]
        nets, pipe_problems = oil.fluid_networks(live)
        where = {}
        for i, net in enumerate(nets):
            net["members"] = [(index[n], b) for n, b in net["members"]]
            net["fluids"] = {f: [(index[n], b, k) for n, b, k in v] for f, v in net["fluids"].items()}
            for n, _ in net["members"]:
                for t in footprint(self.ents[n]):
                    if self.ents[n]["item"] in oil.PIPES or kind(self.ents[n]) in ("storage-tank", "pump"):
                        where[t] = i
        return nets, pipe_problems, where

    def fluid_problems(self):
        live = [e for e in self.ents if e is not None]
        index = [n for n, e in enumerate(self.ents) if e is not None]
        problems, _ = oil.check_fluids(live)
        out = []
        for p in problems:
            plan = "?"
            for n in index:
                e = self.ents[n]
                if f"({e['x']}, {e['y']})" in p or any(str(t) in p for t in footprint(e)[:1]) and e["item"] in oil.PIPES:
                    plan = self.owner[n]
                    break
            out.append((plan, p))
        return out

    # --- who takes from whom -----------------------------------------------------------
    def feeds(self):
        """Belt handovers found in the plans: {(from plan, to plan): [(tile, items)]} for
        every belt tile of one plan that flows into a belt tile of another."""
        out = defaultdict(list)
        for t, os_ in self.nxt.items():
            a = self.owners[self.belts[t]]
            for o in os_:
                b = self.owners[self.belts[o]]
                if a & b:
                    continue
                out[(self.owner[self.belts[t]], self.owner[self.belts[o]])].append((o, tuple(sorted(self.items[t]))))
        for n, src, dst in self.inserters:
            for end, into in ((src, True), (dst, False)):
                m = self.belts.get(end, self.at.get(end))
                if m is None or self.owners[m] & self.owners[n]:
                    continue
                pair = (self.owner[m], self.owner[n]) if into else (self.owner[n], self.owner[m])
                s = self.belts.get(src, self.at.get(src))
                key = src if src in self.belts else s
                out[pair].append((end, tuple(sorted(self.items[key])) if key is not None else ()))
        return out


# --- the ledger ---------------------------------------------------------------------------

def check_links(m, led):
    """Every declared handover against the model: [(id, ok, text)]."""
    out = []
    nets = where = None
    for h in led.get("handovers", []):
        hid = h.get("id") or f"{h['from']}>{h['to']}"
        what = h.get("item") or h.get("fluid")
        if not (PLANS / f"{h['from']}.json").exists() or not (PLANS / f"{h['to']}.json").exists():
            out.append((hid, False, f"plan file missing ({h['from']} or {h['to']})"))
            continue
        if h["from"] not in m.names or h["to"] not in m.names:
            out.append((hid, True, "skipped: a plan of this handover is replaced or out of scope"))
            continue
        t = tuple(h["at"])
        if "fluid" in h:
            if nets is None:
                nets, _, where = m.fluids()
            i = where.get(t)
            if i is None:
                out.append((hid, False, f"no pipe at {t}"))
                continue
            users = nets[i]["fluids"].get(what, [])
            src = [n for n, _, k in users if k == "output" and h["from"] in m.owners[n]]
            dst = [n for n, _, k in users if k in ("input", "input-output") and h["to"] in m.owners[n]]
            tank = [n for n in nets[i].get("tanks", [])]
            others = sorted(f for f in nets[i]["fluids"] if f not in (None, what))
            if others:
                out.append((hid, False, f"pipe at {t} also carries {', '.join(others)}"))
            elif not src:
                out.append((hid, False, f"no {what} output of {h['from']} on the network of the pipe at {t}"))
            elif not dst:
                out.append((hid, False, f"no {what} input of {h['to']} on the network of the pipe at {t}"))
            elif h.get("rate", 0) < h.get("need", 0):
                out.append((hid, False, f"{what}: {h['rate']}/s delivered, {h['need']}/s needed"))
            else:
                out.append((hid, True, f"{what} {h['from']} -> {h['to']} through the pipe at {t} "
                                       f"({len(src)} sources, {len(dst)} users)"))
            continue
        target = m.belts.get(t, m.at.get(t))
        if target is None:
            out.append((hid, False, f"nothing at {t}"))
            continue
        if h["to"] not in m.owners[target] and h["from"] not in m.owners[target]:
            out.append((hid, False, f"{m.ents[target]['item']} at {t} belongs to {m.who(target)}, not {h['to']}"))
            continue
        if h.get("dir") and m.ents[target].get("dir", "north") != h["dir"] and t in m.belts:
            out.append((hid, False, f"belt at {t} heads {m.ents[target].get('dir', 'north')}, declared {h['dir']}"))
            continue
        # From: something of the producing plan must flow or drop into the tile...
        feeders = [m.belts[p] for p in m.prev.get(t, [])] + [n for end in footprint(m.ents[target]) for n in m.drops.get(end, [])]
        if h["to"] not in m.owners[target]:
            # ...or the tile is the producer's last and the consumer takes from it.
            takers = [m.belts[o] for o in m.nxt.get(t, [])] + m.grabs.get(t, [])
            ok_to = any(h["to"] in m.owners[n] for n in takers)
            ok_from = True
        else:
            ok_from = any(h["from"] in m.owners[n] for n in feeders) or h["from"] in m.owners[target]
            ok_to = True
        key = t if t in m.belts else target
        carried = m.items[key]
        if not ok_from:
            out.append((hid, False, f"nothing of {h['from']} flows into {t} (fed by {sorted({m.who(n) for n in feeders}) or 'nothing'})"))
        elif not ok_to:
            out.append((hid, False, f"nothing of {h['to']} takes from {t}"))
        elif what not in carried:
            out.append((hid, False, f"{t} carries {sorted(carried) or 'nothing'}, not {what}"))
        elif h.get("rate", 0) < h.get("need", 0):
            out.append((hid, False, f"{what}: {h['rate']}/min delivered, {h['need']}/min needed"))
        else:
            out.append((hid, True, f"{what} {h['from']} -> {h['to']} at {t}"
                        + (f", {h['rate']} of {h['need']}/min" if "need" in h else "")))
    return out


def check_lanes(led):
    """Supply against demand of each shared lane at each stage: [(stage, lane, supply, demand, ok, detail)].
    A stage counts the plans of its own list and of every stage before it."""
    out = []
    have = set()
    for stage in led.get("stages", []):
        have |= set(stage["plans"])
        for lane, spec in led.get("lanes", {}).items():
            give = {p: r for p, r in spec.get("gives", {}).items() if p in have}
            take = {p: r for p, r in spec.get("takes", {}).items() if p in have}
            if not take:
                continue
            s, d = sum(give.values()), sum(take.values())
            cap = spec.get("cap", BELT_MAX)
            ok = min(s, cap) + 1e-6 >= d
            out.append((stage["name"], lane, s, d, cap, ok, give, take))
    return out


def check_graph(m, graph):
    """plan-graph.json against the plans: every plan file has an entry (or belongs to a family,
    or is ignored by the ledger), every need exists, and a plan that takes belt items, power
    or a declared handover from another plan needs it, directly or through its needs.
    [(plan, text)]"""
    plans = graph["plans"]
    families = graph.get("families", {})
    led = ledger()
    out = []

    def closure(p, seen=None):
        seen = set() if seen is None else seen
        for q in plans.get(p, {}).get("needs", []):
            if q not in seen:
                seen.add(q)
                closure(q, seen)
        return seen

    files = {q.stem: json.loads(q.read_text(encoding="utf-8")).get("replaces", []) for q in PLANS.glob("*.json")}
    for name in sorted(files):
        if name not in plans and not ignored(name, led) and not any(name.startswith(f) for f in families):
            out.append((name, "has a plan file but no entry in plan-graph.json"))
    for name, spec in plans.items():
        if name not in files:
            out.append((name, "is in plan-graph.json but has no plan file"))
        for q in spec.get("needs", []):
            if q not in plans:
                out.append((name, f"needs {q}, which is not in plan-graph.json"))
            elif plans[q].get("optional") and not spec.get("optional"):
                out.append((name, f"needs {q}, which is optional (never queued by itself)"))
    # Later versions stand for what they replace, both ways.
    alias = defaultdict(set)
    for n, rep in files.items():
        for r in rep:
            alias[n].add(r)
            alias[r].add(n)
    upgrades = {n for n in m.names if all(e.get("replace") for e in json.loads((PLANS / f"{n}.json").read_text(encoding="utf-8"))["entities"])}
    wanted = defaultdict(dict)
    for (a, b), spots in m.feeds().items():
        carried = sorted({i for _, items in spots for i in items})
        if carried:
            wanted[b].setdefault(a, f"{', '.join(carried[:3])} at {spots[0][0]}")
    _, power_needs = m.power()
    for b, needs in power_needs.items():
        for a in needs:
            wanted[b].setdefault(a, "power")
    for h in led.get("handovers", []):
        if h["from"] in m.names and h["to"] in m.names:
            wanted[h["to"]].setdefault(h["from"], f"{h.get('item') or h.get('fluid')} (declared)")
    for b, froms in sorted(wanted.items()):
        if b not in plans or b in upgrades or plans[b].get("class") == "defence" or b in led.get("standing", []):
            continue   # (the ammo lines of the defence plans feed each other both ways)
        have = closure(b)
        have |= {x for h in list(have) for x in alias[h]}
        for a, what in sorted(froms.items()):
            if a in have or a == b or a == STANDING or a not in plans or a in upgrades:
                continue
            if b in closure(a) or alias[b] & closure(a):
                continue   # the other one is built later and reaches back into this one's ground
            out.append((b, f"takes {what} from {a} but does not need it in plan-graph.json"))
    return out


# --- command line ---------------------------------------------------------------------------

def report(title, rows, verbose=True, limit=60):
    print(f"{title}: " + (f"{len(rows)} open" if rows else "ok"))
    if verbose:
        for r in rows[:limit]:
            print("  " + r)
        if len(rows) > limit:
            print(f"  ... {len(rows) - limit} more")
    return len(rows)


def allowed(led, section):
    """Findings the ledger accepts, each with its reason: {text fragment: reason}."""
    return {a["match"]: a["why"] for a in led.get("accept", []) if a.get("in", section) == section}


def split_accepted(rows, accept):
    open_, ok = [], []
    for r in rows:
        why = next((w for frag, w in accept.items() if frag in r), None)
        (ok if why else open_).append(r if not why else f"{r}  [accepted: {why}]")
    return open_, ok


def check(verbose=True, names=None):
    led = ledger()
    graph = json.loads(GRAPH.read_text(encoding="utf-8"))
    m = Model(names, inlets={tuple(i["at"]): i["item"] for i in led.get("inlets", [])})
    n_open = 0
    print(f"integrate: {len(m.names)} plans, {sum(e is not None for e in m.ents)} entities, {len(m.belts)} belt tiles")

    rows = [f"{plan}: {text}" for plan, text in m.flow_problems()]
    for (plan, combo), tiles in sorted(m.mixed().items()):
        rows.append(f"{plan}: {len(tiles)} belt tiles carry {' | '.join(combo)} (first {min(tiles)})")
    open_, ok = split_accepted(rows, allowed(led, "flow"))
    n_open += report("flow", open_, verbose)
    if verbose and ok:
        print(f"  ({len(ok)} accepted, see `bin/integrate flow -v`)")

    rows = [f"{hid}: {text}" for hid, good, text in check_links(m, led) if not good]
    n_open += report(f"links ({len(led.get('handovers', []))} declared)", rows, verbose)

    rows = []
    for stage, lane, s, d, cap, ok_, give, take in check_lanes(led):
        if not ok_:
            rows.append(f"{stage}: {lane} supply {s:g} (belt {cap}) < demand {d:g}/min  "
                        f"gives {give} takes {take}")
    open_, ok = split_accepted(rows, allowed(led, "lanes"))
    n_open += report("lanes", open_, verbose)
    if verbose:
        for r in ok:
            print("  " + r)

    rows = [f"{plan}: {text}" for plan, k, text in m.hand_fed() if k == "supply"]
    open_, ok = split_accepted(rows, allowed(led, "chests"))
    n_open += report("hand-filled chests", open_, verbose)
    ammo = [1 for _, k, _ in m.hand_fed() if k == "ammo"]
    if verbose:
        print(f"  ({len(ok)} accepted; {len(ammo)} turrets and ammo chests are filled once and kept up by the "
              f"quartermaster, `bin/integrate chests`)")

    islands, _ = m.power()
    rows = [f"{plan}: {len(ps)} poles reach no standing pole through any plan (first {ps[0]})" for plan, ps in sorted(islands.items())]
    rows += [f"{plan}: {text}" for plan, text in m.unpowered()]
    open_, ok = split_accepted(rows, allowed(led, "power"))
    n_open += report("power", open_, verbose)

    rows = [f"{plan}: {text}" for plan, text in m.fluid_problems()]
    open_, ok = split_accepted(rows, allowed(led, "fluids"))
    n_open += report("fluids", open_, verbose)
    if verbose:
        for r in ok:
            print("  " + r)

    rows = [f"{plan}: {text}" for plan, text in check_graph(m, graph)]
    open_, ok = split_accepted(rows, allowed(led, "graph"))
    n_open += report("graph", open_, verbose)

    n_labs, got = m.labs()
    want = led.get("labs", {})
    print(f"labs: {n_labs} in the plans; " + ", ".join(f"{p.split('-')[0]} {c}" for p, c in sorted(got.items())))
    for pack, need in want.items():
        if got.get(pack, 0) < need:
            print(f"  {pack}: reaches {got.get(pack, 0)} labs, {need} wanted")
            n_open += 1
    print(f"integrate: {n_open} open" if n_open else "integrate: everything connects")
    return n_open


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    flags = {a for a in sys.argv[1:] if a.startswith("-") and not a[1:].replace(".", "").isdigit()}
    args = [a for a in sys.argv[1:] if a not in flags]
    cmd = args[0] if args else "help"
    led = ledger()
    inlets = {tuple(i["at"]): i["item"] for i in led.get("inlets", [])}
    if cmd == "check":
        sys.exit(1 if check(verbose="-q" not in flags) else 0)
    if cmd == "help":
        print(__doc__)
        return
    m = Model(inlets=inlets)
    if cmd == "flow":
        rows = [f"{plan}: {text}" for plan, text in m.flow_problems()]
        open_, ok = split_accepted(rows, allowed(led, "flow"))
        report("flow", open_)
        if "-v" in flags:
            for r in ok:
                print("  " + r)
    elif cmd == "links":
        for hid, good, text in check_links(m, led):
            print(f"  {'ok  ' if good else 'OPEN'} {hid}: {text}")
    elif cmd == "lanes":
        for stage, lane, s, d, cap, ok_, give, take in check_lanes(led):
            print(f"  {'ok  ' if ok_ else 'SHORT'} {stage:14} {lane:22} supply {s:6g} demand {d:6g}  (belt {cap})")
    elif cmd == "chests":
        for plan, k, text in m.hand_fed():
            print(f"  {k:6} {plan}: {text}")
    elif cmd == "power":
        islands, need = m.power()
        for plan, ps in sorted(islands.items()):
            print(f"  ISLAND {plan}: {len(ps)} poles, first {ps[0]}")
        for plan, needs in sorted(need.items()):
            if needs:
                print(f"  {plan} gets its power through {', '.join(sorted(needs))}")
        for plan, text in m.unpowered():
            print(f"  {plan}: {text}")
    elif cmd == "graph":
        for plan, text in check_graph(m, json.loads(GRAPH.read_text(encoding="utf-8"))):
            print(f"  {plan}: {text}")
    elif cmd == "feeds":
        for (a, b), spots in sorted(m.feeds().items()):
            kinds = Counter(i for _, items in spots for i in items)
            print(f"  {a} -> {b}: {len(spots)} spots, first {spots[0][0]}, {dict(kinds)}")
    elif cmd == "at":
        t = (int(args[1]), int(args[2]))
        for label, table in (("belt", m.belts), ("entity", m.at)):
            if t in table:
                n = table[t]
                key = t if label == "belt" else n
                print(f"  {label}: {m.ents[n]} of {m.who(n)}; carries {sorted(m.items[key])}; "
                      f"from {m.prev.get(t)} to {m.nxt.get(t)}; got {sorted(m.got[n])}")
    elif cmd == "ends":
        plan = args[1]
        for t in m.heads():
            if plan in m.owners[m.belts[t]]:
                fed = "inserter" if t in m.drops else "drill" if t in m.drill_on else "inlet" if t in m.inlets else "NOTHING"
                print(f"  head {t} {m.ents[m.belts[t]].get('dir', 'north')} fed by {fed}; carries {sorted(m.items[t])}")
        for t, os_ in sorted(m.nxt.items()):
            n = m.belts[t]
            if plan not in m.owners[n]:
                continue
            if not os_:
                print(f"  tail {t} {m.ents[n].get('dir', 'north')} carries {sorted(m.items[t])}; taken by inserter: {t in m.grabs}")
            for o in os_:
                if not (m.owners[m.belts[o]] & m.owners[n]):
                    print(f"  out  {t} -> {o} of {m.who(m.belts[o])} carries {sorted(m.items[t])}")
        for t, ps in sorted(m.prev.items()):
            if t in m.belts and plan in m.owners[m.belts[t]]:
                for p in ps:
                    if not (m.owners[m.belts[p]] & m.owners[m.belts[t]]):
                        print(f"  in   {p} of {m.who(m.belts[p])} -> {t} carries {sorted(m.items[p])}")
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
