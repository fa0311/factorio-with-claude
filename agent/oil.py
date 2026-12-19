"""The oil stage: pumpjacks, pipes, refineries and chemical plants, generated from code.

  bin/oil                     list the stages
  bin/oil STAGE [-q]          generate plans/STAGE.json, print a picture, the bill and the check
  bin/oil all                 generate every oil stage in order
  bin/oil check PLAN...       check plan files: overlaps, fluid networks, power (any plan, not only oil)
  bin/oil protos              re-read the prototype cache from the game (read-only)

Everything about entities that matters for fluids and power (footprints, fluid box
connections, which fluid box a recipe uses, pole reach) is read from the game once and
cached in runtime/prototypes.json, so planning and checking work offline afterwards.

Geography (docs/oil.md): crude comes by pipe from the east field (167..180, -24..-16), water
by pipe from the lake south of the base; the refinery block stands east of the main bus at
x = 60..97, y = -116..-104, and its plastic and sulfur belts end where the bus can take them
as its next two lanes (x = 35 and 38).
"""
import heapq
import json
import math
import sys
from collections import defaultdict

from . import layout
from .layout import OPPOSITE, PLANS, STEP, Plan
from .paths import RUNTIME

DIRS = ["north", "east", "south", "west"]
CACHE = RUNTIME / "prototypes.json"
PIPES = ("pipe", "pipe-to-ground")

# --- prototypes ---------------------------------------------------------------------------

PROTO_LUA = r'''
local names = helpers.json_to_table([==[%s]==])
local out = {entities = {}, recipes = {}}
for _, n in ipairs(names.entities) do
  local item = prototypes.item[n]
  local p = (item and item.place_result) or prototypes.entity[n]
  if p then
    local cb = p.collision_box
    local r = {name = p.name, type = p.type, w = p.tile_width, h = p.tile_height,
               box = {cb.left_top.x, cb.left_top.y, cb.right_bottom.x, cb.right_bottom.y},
               electric = p.electric_energy_source_prototype ~= nil, fluidboxes = {}}
    if p.type == "electric-pole" then
      r.supply = p.get_supply_area_distance()
      r.wire = p.get_max_wire_distance()
    end
    for i, fb in ipairs(p.fluidbox_prototypes or {}) do
      local b = {kind = fb.production_type, filter = fb.filter and fb.filter.name, conns = {}}
      for _, c in ipairs(fb.pipe_connections) do
        local ps = {}
        for k, q in ipairs(c.positions or {}) do ps[k] = {q.x, q.y} end
        table.insert(b.conns, {positions = ps, direction = c.direction,
                               type = c.connection_type, max = c.max_underground_distance})
      end
      r.fluidboxes[i] = b
    end
    out.entities[n] = r
  end
end
for _, n in ipairs(names.recipes) do
  local r = prototypes.recipe[n]
  if r then
    local function list(t)
      local o = {}
      for _, x in pairs(t) do table.insert(o, {x.type, x.name, x.amount or 0, x.fluidbox_index or 0}) end
      return o
    end
    out.recipes[n] = {ingredients = list(r.ingredients), products = list(r.products), energy = r.energy}
  end
end
rcon.print(helpers.table_to_json(out))
'''


class Protos:
    """Entity and recipe prototypes as the game reports them (cached)."""

    def __init__(self):
        self.data = json.loads(CACHE.read_text()) if CACHE.exists() else {"entities": {}, "recipes": {}}

    def need(self, entities=(), recipes=()):
        missing_e = sorted({e for e in entities if e not in self.data["entities"]})
        missing_r = sorted({r for r in recipes if r and r not in self.data["recipes"]})
        if not (missing_e or missing_r):
            return
        from . import rcon
        payload = json.dumps({"entities": missing_e, "recipes": missing_r})
        got = json.loads(rcon.lua(PROTO_LUA % payload, timeout=60).strip())
        self.data["entities"].update(got.get("entities") or {})
        self.data["recipes"].update(got.get("recipes") or {})
        for n in missing_e:
            self.data["entities"].setdefault(n, None)  # not an entity: remember that too
        CACHE.write_text(json.dumps(self.data, indent=0, sort_keys=True))

    def entity(self, item):
        self.need([item])
        return self.data["entities"][item]

    def recipe(self, name):
        self.need(recipes=[name])
        return self.data["recipes"][name]

    def size(self, item, direction="north"):
        p = self.entity(item)
        w, h = (p["w"], p["h"]) if p else (1, 1)
        return (h, w) if direction in ("east", "west") else (w, h)


PROTOS = Protos()


def register_sizes(items):
    """Tell layout.Plan about footprints bigger than 1x1 (read from the game)."""
    PROTOS.need(items)
    for item in items:
        w, h = PROTOS.size(item)
        if (w, h) != (1, 1):
            layout.SIZE.setdefault(item, (w, h))


OIL_ITEMS = ["pumpjack", "oil-refinery", "chemical-plant", "storage-tank", "pump", "offshore-pump",
             "pipe", "pipe-to-ground", "small-electric-pole", "medium-electric-pole",
             "electric-mining-drill", "inserter", "long-handed-inserter", "transport-belt",
             "underground-belt", "splitter"]


# --- geometry -----------------------------------------------------------------------------

def rot(direction_value, facing):
    """A connection direction from the prototype (defines.direction value for an entity
    facing north) turned with the entity."""
    return DIRS[(int(direction_value) // 4 + DIRS.index(facing)) % 4]


def footprint(ent):
    """Tiles an entity of a plan covers (plan entities store centres)."""
    w, h = PROTOS.size(ent["item"], ent.get("dir", "north"))
    x, y = round(ent["x"] - w / 2), round(ent["y"] - h / 2)
    return [(x + i, y + j) for i in range(w) for j in range(h)]


def connections(ent):
    """Fluid connections of a plan entity: [(fluidbox index, own tile, direction, type, max)].
    The neighbour tile is own tile + direction; for an underground connection the partner
    is up to `max` tiles away along it."""
    p = PROTOS.entity(ent["item"])
    if not p:
        return []
    facing = ent.get("dir", "north")
    k = DIRS.index(facing)
    out = []
    for i, fb in enumerate(p["fluidboxes"], 1):
        for c in fb["conns"]:
            if not c["positions"]:
                continue
            px, py = c["positions"][k]
            tile = (math.floor(ent["x"] + px), math.floor(ent["y"] + py))
            out.append((i, tile, rot(c["direction"], facing), c["type"], c.get("max")))
    return out


def box_fluids(ent):
    """Which fluid each fluid box of a placed entity holds: {index: fluid or None}.
    Boxes with a filter keep it; a recipe fills its input and output boxes (an explicit
    fluidbox_index, otherwise in order among the boxes of that kind); a pumpjack yields the
    resource under it; an offshore pump water. Pipes are left out (their network decides)."""
    p = PROTOS.entity(ent["item"])
    if not p or p["type"] in ("pipe", "pipe-to-ground", "storage-tank", "pump"):
        return {}
    boxes = {i: fb.get("filter") for i, fb in enumerate(p["fluidboxes"], 1)}
    if p["type"] == "mining-drill":
        return {i: ent.get("fluid", "crude-oil") for i in boxes}
    if p["type"] == "offshore-pump":
        return {i: ent.get("fluid", "water") for i in boxes}
    if p["type"] == "assembling-machine":
        recipe = ent.get("recipe") and PROTOS.recipe(ent["recipe"])
        boxes = {i: None for i in boxes}
        if recipe:
            for kind, key in (("input", "ingredients"), ("output", "products")):
                slots = [i for i, fb in enumerate(p["fluidboxes"], 1) if fb["kind"] == kind]
                free = list(slots)
                fluids = [r for r in recipe[key] if r[0] == "fluid"]
                for r in fluids:
                    if r[3]:
                        boxes[slots[r[3] - 1]] = r[1]
                        free.remove(slots[r[3] - 1])
                for r in fluids:
                    if not r[3]:
                        boxes[free.pop(0)] = r[1]
    return boxes


def box_kind(ent, i):
    p = PROTOS.entity(ent["item"])
    return p["fluidboxes"][i - 1]["kind"]


# --- the checker --------------------------------------------------------------------------

def load(names):
    """Entities of the named plans (stems or paths): [(plan, entity)]."""
    out = []
    for n in names:
        path = PLANS / f"{n}.json" if "/" not in str(n) and not str(n).endswith(".json") else n
        data = json.loads(open(path, encoding="utf-8").read())
        out.extend((data["name"], e) for e in data["entities"])
    return out


def fluid_networks(ents):
    """Join fluid boxes into networks. Returns (networks, problems) where each network is
    {"members": [(entity index, box)], "fluids": {fluid: [(entity index, box, kind)]}}."""
    problems = []
    PROTOS.need({e["item"] for e in ents})
    at = {}
    for n, e in enumerate(ents):
        for t in footprint(e):
            at[t] = n
    parent = {}

    def find(a):
        parent.setdefault(a, a)
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    conns = {n: connections(e) for n, e in enumerate(ents)}
    for n, cs in conns.items():
        for box, tile, d, kind, reach in cs:
            find((n, box))
            dx, dy = STEP[d]
            if kind == "underground":
                partner = None
                for k in range(1, (reach or 10) + 1):
                    t = (tile[0] + dx * k, tile[1] + dy * k)
                    m = at.get(t)
                    if m is not None and ents[m]["item"] == ents[n]["item"]:
                        back = [c for c in conns[m] if c[3] == "underground" and c[2] == OPPOSITE[d]]
                        if back:
                            partner = (m, back[0][0])
                        else:
                            problems.append(f"{ents[n]['item']} at {tile} dives into the pipe-to-ground at {t} that faces the other way")
                        break
                if partner:
                    parent[find((n, box))] = find(partner)
                else:
                    if not any("dives" in p and str(tile) in p for p in problems):
                        problems.append(f"{ents[n]['item']} at {tile} has no partner within {reach} tiles to the {d}")
                continue
            nb = (tile[0] + dx, tile[1] + dy)
            m = at.get(nb)
            if m is None:
                continue
            for box2, tile2, d2, kind2, _ in conns[m]:
                if kind2 == "normal" and tile2 == nb and d2 == OPPOSITE[d]:
                    parent[find((n, box))] = find((m, box2))
    nets = defaultdict(lambda: {"members": [], "fluids": defaultdict(list)})
    for n, e in enumerate(ents):
        fluids = box_fluids(e)
        for box in {c[0] for c in conns[n]}:
            net = nets[find((n, box))]
            net["members"].append((n, box))
            if e["item"] not in PIPES and PROTOS.entity(e["item"])["type"] not in ("storage-tank", "pump"):
                net["fluids"][fluids.get(box)].append((n, box, box_kind(e, box)))
    return list(nets.values()), problems


def check_fluids(ents, mine=None):
    """Problems with the fluids of `ents`; only entities with index in `mine` are blamed."""
    mine = set(range(len(ents))) if mine is None else set(mine)
    nets, problems = fluid_networks(ents)
    problems = [p for p in problems]  # pipe problems are about pipes of any plan given
    name = lambda n: f"{ents[n]['item']} at ({ents[n]['x']}, {ents[n]['y']})"
    for net in nets:
        involved = {n for n, _ in net["members"]}
        if not involved & mine:
            continue
        fluids = {f: v for f, v in net["fluids"].items() if f is not None}
        if len(fluids) > 1:
            problems.append("fluids mix: " + "; ".join(f"{f} from {name(v[0][0])}" for f, v in fluids.items()))
        unused = net["fluids"].get(None, [])
        if unused and len(net["members"]) > 1:
            for n, box, _ in unused:
                if n in mine:
                    problems.append(f"{name(n)}: fluid box {box} is not used by its recipe but is connected")
        for f, users in fluids.items():
            kinds = {k for _, _, k in users}
            for n, box, kind in users:
                if n not in mine:
                    continue
                if len(net["members"]) == 1:
                    problems.append(f"{name(n)}: {f} box {box} is not connected")
                elif kind == "input" and not kinds & {"output"}:
                    problems.append(f"{name(n)}: {f} input has no source in its network")
                elif kind == "output" and not kinds & {"input", "input-output"}:
                    problems.append(f"{name(n)}: {f} output goes nowhere (no consumer in its network)")
    return problems, nets


def check_power(ents, mine=None, anchors=()):
    """Every electric entity of `mine` in some pole's supply area; every pole of `mine`
    wired (through any poles) to one of `anchors` (pole centres known to be powered)."""
    mine = set(range(len(ents))) if mine is None else set(mine)
    PROTOS.need({e["item"] for e in ents})
    problems = []
    poles = [n for n, e in enumerate(ents) if PROTOS.entity(e["item"]) and PROTOS.entity(e["item"])["type"] == "electric-pole"]
    for n in mine:
        e = ents[n]
        p = PROTOS.entity(e["item"])
        if not p or not p["electric"] or p["type"] == "electric-pole":
            continue
        x1, y1, x2, y2 = e["x"] + p["box"][0], e["y"] + p["box"][1], e["x"] + p["box"][2], e["y"] + p["box"][3]
        if e.get("dir") in ("east", "west"):
            x1, y1, x2, y2 = e["x"] - p["box"][3], e["y"] + p["box"][0], e["x"] - p["box"][1], e["y"] + p["box"][2]
        ok = False
        for q in poles:
            s = PROTOS.entity(ents[q]["item"])["supply"]
            if x1 < ents[q]["x"] + s and x2 > ents[q]["x"] - s and y1 < ents[q]["y"] + s and y2 > ents[q]["y"] - s:
                ok = True
                break
        if not ok:
            problems.append(f"{e['item']} at ({e['x']}, {e['y']}) is in no pole's supply area")
    # Wires: union poles within reach; anchors are extra powered points.
    nodes = [(ents[q]["x"], ents[q]["y"], PROTOS.entity(ents[q]["item"])["wire"], q) for q in poles]
    nodes += [(ax, ay, aw, None) for ax, ay, aw in anchors]
    comp = list(range(len(nodes)))

    def find(a):
        while comp[a] != a:
            comp[a] = comp[comp[a]]
            a = comp[a]
        return a

    for i in range(len(nodes)):
        for j in range(i + 1, len(nodes)):
            a, b = nodes[i], nodes[j]
            if math.dist(a[:2], b[:2]) <= min(a[2], b[2]):
                comp[find(i)] = find(j)
    powered = {find(i) for i, nd in enumerate(nodes) if nd[3] is None}
    for i, nd in enumerate(nodes):
        if nd[3] is not None and nd[3] in mine and find(i) not in powered:
            problems.append(f"pole at ({nd[0]}, {nd[1]}) is not wired to the powered network")
    return problems


def world_poles(world):
    out = []
    for name, x, y in world.db.execute("select name, x, y from entity where type = 'electric-pole'"):
        p = PROTOS.entity(name)
        out.append((x, y, p["wire"] if p else 7.5))
    return out


def check(names, verbose=True):
    """Check the named plans together with every other plan file (they are context:
    sources, consumers and powered poles). Returns the list of problems."""
    from .world import World
    others = [p.stem for p in sorted(PLANS.glob("*.json")) if p.stem not in names]
    ents_mine = load(names)
    ents_other = load(others)
    ents = [e for _, e in ents_mine] + [e for _, e in ents_other]
    mine = range(len(ents_mine))
    problems = []
    # Overlaps among the checked plans, and with the others.
    seen = {}
    for n, e in enumerate(ents):
        for t in footprint(e):
            if t in seen:
                m = seen[t]
                same = ents[m]["item"] == e["item"] and len(footprint(e)) == 1
                if (n in mine or m in mine) and not same:
                    problems.append(f"overlap at {t}: {ents[m]['item']} and {e['item']}")
            else:
                seen[t] = n
    world = World()
    pole_anchors = world_poles(world)
    for n, e in enumerate(ents_other):
        p = PROTOS.entity(e["item"])
        if p and p["type"] == "electric-pole":
            pole_anchors.append((e["x"], e["y"], p["wire"]))
    fp, _ = check_fluids(ents, mine)
    problems += fp
    problems += check_power([e for _, e in ents_mine], None, pole_anchors)
    if verbose:
        print(f"check {', '.join(names)}: {len(ents_mine)} entities, " + (f"{len(problems)} problems" if problems else "ok"))
        for p in problems:
            print("  " + p)
    return problems


# --- fluid-aware plan ---------------------------------------------------------------------

class FluidPlan(Plan):
    """A Plan that knows which fluid each of its pipes carries and lays pipes by search."""

    UG = 10  # pipe-to-ground reach (read from the game in __init__)

    def __init__(self, name, description="", **kw):
        register_sizes(OIL_ITEMS)
        super().__init__(name, description, **kw)
        self.UG = next(c[4] for c in connections({"item": "pipe-to-ground", "x": 0.5, "y": 0.5, "dir": "north"})
                       if c[3] == "underground")
        self.machines = []  # indices of entities with fluid boxes
        self.port = {}      # tile -> (fluid or None, direction from that tile into the box)
        self.pipe = {}      # tile -> (fluid, item, dir)
        self.dive = defaultdict(set)  # tile -> axes ("x"/"y") along which a pipe passes below
        self._foreign()

    def _foreign(self):
        """Pipes and fluid ports of the other plans and of the map, with their fluids where known."""
        others = [p.stem for p in sorted(PLANS.glob("*.json")) if p.stem != self.name]
        ents = [e for _, e in load(others)]
        nets, _ = fluid_networks(ents)
        fluid_of = {}
        for net in nets:
            fs = [f for f in net["fluids"] if f]
            for n, _ in net["members"]:
                fluid_of[n] = fs[0] if len(fs) == 1 else "?"
        for n, e in enumerate(ents):
            fl = box_fluids(e)
            for box, tile, d, kind, _ in connections(e):
                if e["item"] in PIPES:
                    if kind == "normal":
                        self.pipe[tile] = (fluid_of.get(n, "?"), e["item"], e.get("dir", "north"))
                elif kind == "normal":
                    dx, dy = STEP[d]
                    self.port[(tile[0] + dx, tile[1] + dy)] = (fl.get(box) or "?", OPPOSITE[d])
        for t, name in self.world.solid.items():
            if t not in self.pipe and (name in PIPES or name in ("boiler", "steam-engine", "offshore-pump", "storage-tank")):
                self.pipe[t] = ("?", "pipe", "north")  # unknown fluid: keep away

    # -- machines --

    def machine(self, item, x, y, dir="north", recipe=None, **extra):
        """Place an entity with fluid boxes and remember what each port wants."""
        if recipe:
            extra["recipe"] = recipe
        if not self.add(item, x, y, dir=dir, **extra):
            return None
        n = len(self.entities) - 1
        e = self.entities[n]
        self.machines.append(n)
        fl = box_fluids(e)
        for box, tile, d, kind, _ in connections(e):
            dx, dy = STEP[d]
            self.port[(tile[0] + dx, tile[1] + dy)] = (fl.get(box), OPPOSITE[d])
        return n

    def ports(self, n, fluid=None):
        """The tiles in front of entity n's fluid ports: [(tile, direction into the box, fluid)]."""
        e = self.entities[n]
        fl = box_fluids(e)
        out = []
        for box, tile, d, kind, _ in connections(e):
            dx, dy = STEP[d]
            if fluid is None or fl.get(box) == fluid:
                out.append(((tile[0] + dx, tile[1] + dy), OPPOSITE[d], fl.get(box)))
        return out

    # -- pipes --

    def _touch_ok(self, t, fluid, d):
        """May a pipe of `fluid` at t have a normal connection toward direction d?"""
        dx, dy = STEP[d]
        nb = (t[0] + dx, t[1] + dy)
        if nb in self.pipe:
            f, item, pd = self.pipe[nb]
            if item == "pipe" or pd == OPPOSITE[d]:
                if f != fluid:
                    return False
        if t in self.port:
            f, into = self.port[t]
            if into == d and f != fluid:
                return False
        return True

    def _free(self, t, avoid):
        return t not in avoid and self._can(*t)

    def can_pipe(self, t, fluid, avoid=()):
        return self._free(t, avoid) and not self.dive.get(t) and all(self._touch_ok(t, fluid, d) for d in DIRS)

    def can_ptg(self, t, fluid, facing, avoid=()):
        axis = "y" if facing in ("north", "south") else "x"
        return self._free(t, avoid) and axis not in self.dive.get(t, ()) and self._touch_ok(t, fluid, facing)

    def _under_clear(self, a, b, axis):
        """No pipe-to-ground on the line strictly between a and b, and not already dived along this axis."""
        dx = (b[0] > a[0]) - (b[0] < a[0])
        dy = (b[1] > a[1]) - (b[1] < a[1])
        t = (a[0] + dx, a[1] + dy)
        while t != b:
            if t in self.pipe and self.pipe[t][1] == "pipe-to-ground":
                ax = "y" if self.pipe[t][2] in ("north", "south") else "x"
                if ax == axis:
                    return False
            if axis in self.dive.get(t, ()):
                return False
            if self.world.solid.get(t) == "pipe-to-ground":
                return False
            t = (t[0] + dx, t[1] + dy)
        return True

    def lay_pipe(self, t, fluid, item="pipe", dir="north"):
        extra = {"dir": dir} if item == "pipe-to-ground" else {}
        if self.add(item, *t, fluid=fluid, **extra):
            self.pipe[t] = (fluid, item, dir)
            return True
        return False

    def connect(self, start, goals, fluid, avoid=(), margin=30, ug_cost=2.2):
        """Lay pipes for `fluid` from `start` to one of `goals` by search.

        start: (tile, into) - the first pipe goes on `tile`; `into` is the direction from
               it to what it connects to (a port, a pipe), or None for a free end.
        goals: {tile: into} - the last pipe goes on one of these tiles and must connect
               toward `into` (None: a plain pipe there connects by itself).
        Plain pipes cost 1, a pipe-to-ground `ug_cost`: long runs go underground, which
        also leaves them walkable and crossable by belts. Adjacent pipes of another fluid,
        ports wanting another fluid and other underground pipes on the same line are
        never touched. Returns the tiles laid, or None (and a problem) when there is no way.
        """
        (s, s_into), goals = start, dict(goals)
        avoid = set(avoid)
        if not goals:
            self.problems.append(f"pipe from {s}: no goal")
            return None
        gx = [g[0] for g in goals] + [s[0]]
        gy = [g[1] for g in goals] + [s[1]]
        lo, hi = (min(gx) - margin, min(gy) - margin), (max(gx) + margin, max(gy) + margin)
        inside = lambda t: lo[0] <= t[0] <= hi[0] and lo[1] <= t[1] <= hi[1]
        h_scale = 2 * ug_cost / (self.UG + 1)

        def h(t):
            return min(abs(t[0] - g[0]) + abs(t[1] - g[1]) for g in goals) * h_scale

        # A state is (tile, kind, heading): kind "p" plain pipe, "x" exit of an underground
        # pair (it continues only straight on), heading = direction we arrived in.
        starts = []
        if self.can_pipe(s, fluid, avoid):
            starts.append(((s, "p", None), 1, [("pipe", s, None)]))
        if s_into:
            head = OPPOSITE[s_into]
            if self.can_ptg(s, fluid, s_into, avoid):
                starts.append(((s, "e", head), ug_cost, [("pipe-to-ground", s, s_into)]))
        heap, best, back = [], {}, {}
        for state, c, lay in starts:
            best[state] = c
            back[state] = (None, lay)
            heapq.heappush(heap, (c + h(s), c, state))
        goal = None
        while heap:
            _, cost, state = heapq.heappop(heap)
            if cost > best.get(state, 1e18):
                continue
            t, kind, head = state
            if t in goals and kind in ("p", "x"):
                into = goals[t]
                if kind == "p" or into is None or into == head:
                    goal = state
                    break
            moves = []
            if kind == "e":  # an entry: the pair's exit somewhere ahead
                dx, dy = STEP[head]
                axis = "y" if head in ("north", "south") else "x"
                for k in range(2, self.UG + 1):
                    to = (t[0] + dx * k, t[1] + dy * k)
                    if not inside(to):
                        break
                    if self.can_ptg(to, fluid, head, avoid) and self._under_clear(t, to, axis):
                        moves.append(((to, "x", head), ug_cost + 0.001 * k, [("pipe-to-ground", to, head)]))
            else:
                for d in DIRS:
                    if kind == "x" and d != head:
                        continue
                    if head and d == OPPOSITE[head]:
                        continue
                    dx, dy = STEP[d]
                    to = (t[0] + dx, t[1] + dy)
                    if not inside(to):
                        continue
                    turn = 0.05 if head and d != head else 0
                    if self.can_pipe(to, fluid, avoid):
                        moves.append(((to, "p", d), 1 + turn, [("pipe", to, None)]))
                    if self.can_ptg(to, fluid, OPPOSITE[d], avoid):
                        moves.append(((to, "e", d), ug_cost + turn, [("pipe-to-ground", to, OPPOSITE[d])]))
            for nxt, step, lay in moves:
                c = cost + step
                if c < best.get(nxt, 1e18):
                    best[nxt] = c
                    back[nxt] = (state, lay)
                    heapq.heappush(heap, (c + h(nxt[0]), c, nxt))
        if goal is None:
            self.problems.append(f"no {fluid} pipe from {s} to any of {sorted(goals)[:4]}...")
            return None
        chain, state = [], goal
        while state is not None:
            prev, lay = back[state]
            chain.extend(reversed(lay))
            state = prev
        chain.reverse()
        laid = []
        for item, t, d in chain:
            if item == "pipe-to-ground":
                self.lay_pipe(t, fluid, item, d)
            else:
                self.lay_pipe(t, fluid)
            laid.append(t)
        # Mark the dives so later pipes keep off those lines.
        for (i1, t1, d1), (i2, t2, d2) in zip(chain, chain[1:]):
            if i1 == i2 == "pipe-to-ground" and d1 == OPPOSITE[d2] and t1 != t2:
                axis = "y" if t1[0] == t2[0] else "x"
                dx = (t2[0] > t1[0]) - (t2[0] < t1[0])
                dy = (t2[1] > t1[1]) - (t2[1] < t1[1])
                t = (t1[0] + dx, t1[1] + dy)
                while t != t2:
                    self.dive[t].add(axis)
                    t = (t[0] + dx, t[1] + dy)
        return laid

    def network_goals(self, fluid, near=None, limit=None):
        """Tiles where a new plain pipe joins this plan's `fluid` pipes."""
        goals = {}
        for t, (f, item, d) in self.pipe.items():
            if f != fluid or t not in self.tiles:
                continue
            sides = DIRS if item == "pipe" else [d]
            for side in sides:
                dx, dy = STEP[side]
                nb = (t[0] + dx, t[1] + dy)
                if self.can_pipe(nb, fluid):
                    goals[nb] = None
        if near and limit:
            goals = dict(sorted(goals.items(), key=lambda g: abs(g[0][0] - near[0]) + abs(g[0][1] - near[1]))[:limit])
        return goals

    def line(self, a, b, fluid):
        """A straight run of plain pipes (a header)."""
        dx = (b[0] > a[0]) - (b[0] < a[0])
        dy = (b[1] > a[1]) - (b[1] < a[1])
        t = a
        while True:
            if not self.can_pipe(t, fluid):
                self.problems.append(f"{fluid} header blocked at {t}")
            self.lay_pipe(t, fluid)
            if t == tuple(b):
                break
            t = (t[0] + dx, t[1] + dy)

    def nearest_pole(self, x, y):
        """The closest pole of the map or another plan: where a new line can start."""
        best = None
        for t, (plan, item) in self.reserved.items():
            if item == "small-electric-pole":
                d = abs(t[0] - x) + abs(t[1] - y)
                if best is None or d < best[0]:
                    best = (d, t)
        for t, item in self.world.solid.items():
            if item == "small-electric-pole":
                d = abs(t[0] - x) + abs(t[1] - y)
                if best is None or d < best[0]:
                    best = (d, t)
        return best[1]

    def check(self):
        """Run the checker on this plan (unsaved) against every plan file."""
        PLANS.mkdir(exist_ok=True)
        tmp = RUNTIME / f"{self.name}.check.json"
        tmp.write_text(json.dumps({"name": self.name, "entities": self.entities}), encoding="utf-8")
        try:
            return check([str(tmp)], verbose=False)
        finally:
            tmp.unlink()

    def draw(self, margin=2):
        extra = {"pipe-to-ground": "=", "pumpjack": "J", "oil-refinery": "R", "chemical-plant": "C",
                 "offshore-pump": "P", "storage-tank": "T", "pump": "p"}
        marks = {}
        for cell, i in self.tiles.items():
            e = self.entities[i]
            if e["item"] == "pipe":
                marks[cell] = {"water": "w", "crude-oil": "o", "petroleum-gas": "g", "heavy-oil": "h",
                               "light-oil": "l", "lubricant": "b", "sulfuric-acid": "a"}.get(e.get("fluid"), "=")
            elif e["item"] == "pipe-to-ground":
                marks[cell] = {"north": "^", "south": "v", "east": ">", "west": "<"}[e["dir"]]
                marks[cell] = {"north": "↑", "south": "↓", "east": "→", "west": "←"}[e["dir"]]
            elif e["item"] in extra:
                marks[cell] = extra[e["item"]]
        saved = self.tiles
        rest = {c: i for c, i in saved.items() if c not in marks}
        base = Plan.draw.__get__(self)
        # Let Plan.draw render the rest, then overlay ours.
        self.tiles = rest
        try:
            xs = [c[0] for c in saved]
            ys = [c[1] for c in saved]
            glyph = {"transport-belt": {"north": "^", "south": "v", "east": ">", "west": "<"},
                     "underground-belt": "u", "splitter": "S", "electric-mining-drill": "D", "inserter": "i",
                     "long-handed-inserter": "l", "small-electric-pole": "+", "medium-electric-pole": "+"}
            for cell, i in rest.items():
                e = self.entities[i]
                g = glyph.get(e["item"], "?")
                marks[cell] = g[e.get("dir", "north")] if isinstance(g, dict) else g
            return self.world.draw(min(xs) - margin, min(ys) - margin, max(xs) + margin + 1, max(ys) + margin + 1, marks)
        finally:
            self.tiles = saved
