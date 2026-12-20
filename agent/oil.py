"""The oil stage: pumpjacks, pipes, refineries and chemical plants, generated from code.

  bin/oil                     list the stages
  bin/oil STAGE [-q]          generate plans/STAGE.json, print a picture, the bill and the check
  bin/oil all                 generate every oil stage in order
  bin/oil check PLAN...       check plan files: overlaps, fluid networks, power (any plan, not only oil)
  bin/oil needs PLAN...       the research each plan waits for and its electric load (asks the game, read-only)
  bin/oil protos              re-read the prototype cache from the game (read-only)
  bin/oil taps [PLAN...]      put TAPS (splitters other plans feed from) into the plan files as they stand

Everything about entities that matters for fluids and power (footprints, fluid box
connections, which fluid box a recipe uses, pole reach) is read from the game once and
cached in runtime/prototypes.json, so planning and checking work offline afterwards.

Geography (docs/oil.md): crude comes by pipe from the east field (167..180, -24..-16), water
by pipe from the lake south of the base, coal by belt from the north end of the coal patch;
the refinery block stands east of the main bus at x = 61..84, y = -138..-130 (the advanced
stage adds headers and chemical plants up to y = -151), and its plastic and sulfur belts
end where the bus takes them as its next two lanes (x = 35 from y = -139, x = 38 from -140).

Stages: oil-water (no research), oil-east (oil-gathering; its pumpjacks trigger
oil-processing), oil-refinery (oil-processing), oil-chemistry (plastics, sulfur-processing),
oil-advanced (advanced-oil-processing, lubricant; replaces oil-refinery and oil-chemistry).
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
             "electric-mining-drill", "inserter", "long-handed-inserter", "fast-inserter", "transport-belt",
             "underground-belt", "splitter"]


# --- geometry -----------------------------------------------------------------------------

def rot(direction_value, facing):
    """A connection direction from the prototype (defines.direction value for an entity
    facing north) turned with the entity."""
    return DIRS[(int(direction_value) // 4 + DIRS.index(facing)) % 4]


def footprint(ent):
    """Tiles an entity of a plan covers (plan entities store centres)."""
    if ent["item"] in layout.RAIL_ITEMS:      # curves, signals, rolling stock: agent/rail.py knows
        from . import rail
        return rail.cells(ent)
    w, h = PROTOS.size(ent["item"], ent.get("dir", "north"))
    x, y = round(ent["x"] - w / 2), round(ent["y"] - h / 2)
    return [(x + i, y + j) for i in range(w) for j in range(h)]


def connections(ent):
    """Fluid connections of a plan entity: [(fluidbox index, own tile, direction, type, max)].
    The neighbour tile is own tile + direction; for an underground connection the partner
    is up to `max` tiles away along it."""
    p = PROTOS.entity(ent["item"])
    if not p or not p["fluidboxes"]:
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
    if p["type"] == "mining-drill":  # a pumpjack's box yields; a drill's takes mining fluid (none here)
        return {i: ent.get("fluid", "crude-oil") if p["fluidboxes"][i - 1]["kind"] == "output" else None for i in boxes}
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
    nets = defaultdict(lambda: {"members": [], "fluids": defaultdict(list), "tanks": []})
    for n, e in enumerate(ents):
        fluids = box_fluids(e)
        for box in {c[0] for c in conns[n]}:
            net = nets[find((n, box))]
            net["members"].append((n, box))
            kind = PROTOS.entity(e["item"])["type"]
            if kind == "storage-tank":
                net["tanks"].append(n)
            elif e["item"] not in PIPES and kind != "pump":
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
                # Drills share mining fluid between neighbours by design; only machines with a
                # recipe must keep their unused boxes free.
                if n in mine and PROTOS.entity(ents[n]["item"])["type"] == "assembling-machine":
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
                elif kind == "output" and not kinds & {"input", "input-output"} and not net["tanks"]:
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


def context(skip):
    """Plan files to check or plan against, except `skip`. Of a plan and the plans it replaces
    (a later version of a stage, e.g. oil-advanced for oil-refinery) the later version is the
    context: every plan north and east of the refinery block connects to the pipes and poles
    of oil-advanced. The plans being checked and their own later versions are never context."""
    out = {}
    for q in sorted(PLANS.glob("*.json")):
        out[q.stem] = json.loads(q.read_text(encoding="utf-8")).get("replaces", [])
    later = {q for q, rep in out.items() if any(r in skip for r in rep)}
    gone = {r for q, rep in out.items() if q not in skip and q not in later for r in rep}
    return [q for q in out if q not in skip and q not in later and q not in gone]


def check(names, verbose=True, exclude=()):
    """Check the named plans together with every other plan file (they are context:
    sources, consumers and powered poles). Returns the list of problems."""
    from .world import World
    exclude = set(exclude)
    for n in names:
        path = PLANS / f"{n}.json" if "/" not in str(n) and not str(n).endswith(".json") else n
        exclude.update(json.loads(open(path, encoding="utf-8").read()).get("replaces", []))
    others = context(set(names) | exclude)
    ents_mine = load(names)
    ents_other = load(others)
    ents = [e for _, e in ents_mine] + [e for _, e in ents_other]
    owner = [n for n, _ in ents_mine] + [n for n, _ in ents_other]
    mine = range(len(ents_mine))
    problems = []
    # Overlaps among the checked plans, and with the others.
    seen = {}
    for n, e in enumerate(ents):
        for t in footprint(e):
            if t in seen:
                m = seen[t]
                same = ents[m]["item"] == e["item"] and len(footprint(e)) == 1
                turned = same and ((ents[m].get("dir", "north"), ents[m].get("ug"))
                                   != (e.get("dir", "north"), e.get("ug")))   # one belt laid two ways
                same = (same and not turned) or e.get("replace") or ents[m].get("replace")  # built over the other on purpose
                if not same and layout.RAIL_ITEMS & {e["item"], ents[m]["item"]}:
                    from . import rail
                    same = rail.shares(e, ents[m])      # rails cross rails, carriages stand on them
                if (n in mine or m in mine) and not same:
                    if turned:
                        problems.append(f"direction at {t}: {e['item']} faces {ents[m].get('dir', 'north')} in "
                                        f"{owner[m]}, {e.get('dir', 'north')} in {owner[n]}")
                    else:
                        problems.append(f"overlap at {t}: {ents[m]['item']} and {e['item']}")
            else:
                seen[t] = n
    world = World()
    pole_anchors = world_poles(world)
    for _, e in ents_other:
        p = PROTOS.entity(e["item"])
        if p and p["type"] == "electric-pole":
            pole_anchors.append((e["x"], e["y"], p["wire"]))
    fp, _ = check_fluids(ents, mine)
    problems += fp
    problems += check_power(ents, mine, pole_anchors)
    if verbose:
        print(f"check {', '.join(names)}: {len(ents_mine)} entities, " + (f"{len(problems)} problems" if problems else "ok"))
        for p in problems:
            print("  " + p)
    return problems


# --- fluid-aware plan ---------------------------------------------------------------------

class FluidPlan(Plan):
    """A Plan that knows which fluid each of its pipes carries and lays pipes by search."""

    UG = 10  # pipe-to-ground reach (read from the game in __init__)

    def __init__(self, name, description="", replaces=(), **kw):
        """`replaces`: plans this one is a superset of (their ground is not in the way and
        their entities are not context)."""
        register_sizes(OIL_ITEMS)
        self.replaces = list(replaces)
        if "reserve" not in kw:
            # Keep off every plan's ground except the plans this one replaces and the later
            # versions of this one (they contain it).
            kw["reserve"] = [q.stem for q in PLANS.glob("*.json") if q.stem not in self.replaces
                             and name not in json.loads(q.read_text(encoding="utf-8")).get("replaces", [])]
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
        ents = [e for _, e in load(context({self.name, *self.replaces}))]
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
            self.port[(tile[0] + dx, tile[1] + dy)] = (fl.get(box, e.get("fluid")), OPPOSITE[d])
        return n

    def ports(self, n, fluid=None):
        """The tiles in front of entity n's fluid ports: [(tile, direction into the box, fluid)]."""
        e = self.entities[n]
        fl = box_fluids(e)
        out = []
        for box, tile, d, kind, _ in connections(e):
            dx, dy = STEP[d]
            f = fl.get(box, e.get("fluid"))
            if fluid is None or f == fluid:
                out.append(((tile[0] + dx, tile[1] + dy), OPPOSITE[d], f))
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
        # never on a line another pair dives along, whichever axis (the game may pair across it)
        return self._free(t, avoid) and not self.dive.get(t) and self._touch_ok(t, fluid, facing)

    def _under_clear(self, a, b, axis):
        """No pipe-to-ground on the line strictly between a and b, and not already dived along this axis."""
        dx = (b[0] > a[0]) - (b[0] < a[0])
        dy = (b[1] > a[1]) - (b[1] < a[1])
        t = (a[0] + dx, a[1] + dy)
        while t != b:
            if t in self.pipe and self.pipe[t][1] == "pipe-to-ground":
                return False      # any pipe-to-ground on the line: whether the game pairs across a
                                  # crossing one is not known, and `check` counts it as a problem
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

    def connect(self, start, goals, fluid, avoid=(), margin=30, ug_cost=2.2, penalty=None):
        """Lay pipes for `fluid` from `start` to one of `goals` by search.

        start: (tile, into) - the first pipe goes on `tile`; `into` is the direction from
               it to what it connects to (a port, a pipe), or None for a free end.
        goals: {tile: into} - the last pipe goes on one of these tiles: a plain pipe (it
               connects all round), or the exit of an underground pair heading `into`.
        Plain pipes cost 1, a pipe-to-ground `ug_cost`: long runs go underground, which
        also leaves them walkable and crossable by belts. `penalty(tile)` adds to the cost of
        every tile covered (to keep a pipe out of an area, e.g. near enemies). Pipes standing
        on a tree or rock cost a little more: the builder has to cut it down first. Adjacent pipes of another fluid,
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
                if kind == "p" or into == head:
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
                        extra = (penalty(to) * k if penalty else 0) + (0.5 if to in self.world.wild else 0)
                        moves.append(((to, "x", head), ug_cost + 0.001 * k + extra, [("pipe-to-ground", to, head)]))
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
                    turn = (0.05 if head and d != head else 0) + (penalty(to) if penalty else 0) \
                        + (0.5 if to in self.world.wild else 0)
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
        # The search keys states by (tile, kind, heading): a path may come back over a tile it
        # already used (under it, or turning near a goal). Search again keeping off such tiles.
        seen, again = set(), set()
        for _, t, _ in chain:
            (again if t in seen else seen).add(t)
        # ...or dives under a pipe-to-ground of its own on the same line.
        ptg = {t: ("y" if d in ("north", "south") else "x") for i, t, d in chain if i == "pipe-to-ground"}
        for (i1, t1, d1), (i2, t2, d2) in zip(chain, chain[1:]):
            if i1 == i2 == "pipe-to-ground" and d1 == OPPOSITE[d2] and t1 != t2:
                axis = "y" if t1[0] == t2[0] else "x"
                dx, dy = (t2[0] > t1[0]) - (t2[0] < t1[0]), (t2[1] > t1[1]) - (t2[1] < t1[1])
                t = (t1[0] + dx, t1[1] + dy)
                while t != t2:
                    if t in ptg:
                        again.add(t)
                    t = (t[0] + dx, t[1] + dy)
        if again and getattr(self, "_retry", 0) < 4:
            self._retry = getattr(self, "_retry", 0) + 1
            try:
                return self.connect(start, goals, fluid, avoid=avoid | again, margin=margin, ug_cost=ug_cost, penalty=penalty)
            finally:
                self._retry -= 1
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

    def network_goals(self, fluid, near=None, limit=None, foreign=False, box=None):
        """Tiles where a new plain pipe joins this plan's `fluid` pipes (with `foreign`, also
        those of other plans, with foreign="only" only those; `box` = (x1, y1, x2, y2) limits
        which pipes count)."""
        goals = {}
        for t, (f, item, d) in self.pipe.items():
            if f != fluid or (t not in self.tiles and not foreign) or (t in self.tiles and foreign == "only"):
                continue
            if box and not (box[0] <= t[0] <= box[2] and box[1] <= t[1] <= box[3]):
                continue
            sides = DIRS if item == "pipe" else [d]
            for side in sides:
                dx, dy = STEP[side]
                nb = (t[0] + dx, t[1] + dy)
                if self.can_pipe(nb, fluid):
                    goals[nb] = OPPOSITE[side]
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

    def nearest_pole(self, x, y, built=True):
        """The closest pole that stands on the map (with built=False, also those of other
        plans): where a new line can start without waiting for another stage."""
        cands = [t for t, item in self.world.solid.items() if item == "small-electric-pole"]
        if not built or not cands:
            cands += [t for t, (plan, item) in self.reserved.items() if item == "small-electric-pole"]
        return min(cands, key=lambda t: abs(t[0] - x) + abs(t[1] - y))

    def save(self, **meta):
        if self.replaces:
            meta = {"replaces": self.replaces, **meta}
        return super().save(**meta)   # one atomic write, "replaces" included

    def check(self):
        """Run the checker on this plan (unsaved) against every plan file."""
        PLANS.mkdir(exist_ok=True)
        tmp = RUNTIME / f"{self.name}.check.json"
        tmp.write_text(json.dumps({"name": self.name, "entities": self.entities}), encoding="utf-8")
        try:
            return check([str(tmp)], verbose=False, exclude=[self.name] + self.replaces)
        finally:
            tmp.unlink()

    def draw(self, margin=2):
        """Plan.draw with fluids: pipes show their fluid's letter (w water, o crude, g gas, h heavy,
        l light, b lubricant, a acid), pipe-to-ground | or - by axis, J pumpjack, R refinery,
        C chemical plant, P offshore pump; % ground of other plans."""
        letter = {"water": "w", "crude-oil": "o", "petroleum-gas": "g", "heavy-oil": "h",
                  "light-oil": "l", "lubricant": "b", "sulfuric-acid": "a"}
        glyph = {"transport-belt": {"north": "^", "south": "v", "east": ">", "west": "<"},
                 "underground-belt": "u", "splitter": "S", "electric-mining-drill": "D", "inserter": "i",
                 "long-handed-inserter": "l", "small-electric-pole": "+", "medium-electric-pole": "+",
                 "pumpjack": "J", "oil-refinery": "R", "chemical-plant": "C", "offshore-pump": "P",
                 "storage-tank": "T", "pump": "p", "iron-chest": "c", "wooden-chest": "c"}
        marks = {}
        for cell, i in self.tiles.items():
            e = self.entities[i]
            if e["item"] == "pipe":
                marks[cell] = letter.get(e.get("fluid"), "=")
            elif e["item"] == "pipe-to-ground":
                marks[cell] = "|" if e["dir"] in ("north", "south") else "-"
            else:
                g = glyph.get(e["item"], "?")
                marks[cell] = g[e.get("dir", "north")] if isinstance(g, dict) else g
        xs, ys = [c[0] for c in marks], [c[1] for c in marks]
        for cell in self.reserved:
            marks.setdefault(cell, "%")
        return self.world.draw(min(xs) - margin, min(ys) - margin, max(xs) + margin + 1, max(ys) + margin + 1, marks)


# --- generators ---------------------------------------------------------------------------

def wells(world, box):
    """Crude-oil tiles inside box (x1, y1, x2, y2): [(tile, yield in %)]."""
    normal = 300000  # crude-oil normal_resource_amount (prototype): 100 % = 10 crude/s per pumpjack
    return sorted(((t, round(a / normal * 100)) for t, (name, a) in world.ore.items()
                   if name == "crude-oil" and box[0] <= t[0] <= box[2] and box[1] <= t[1] <= box[3]))


def pumpjack_field(p, box, goals, phase_power=0, phase_pipes=1, penalty=None, grid=True, trunk=True):
    """Pumpjacks on every crude-oil tile in box, all piped to one collector pipe in the middle
    of the field, and from there one trunk to one of `goals` ({tile: into}, see
    FluidPlan.connect); powered by a pole beside each pumpjack, chained from the nearest pole
    of the base. Returns the number of pumpjacks and their total yield in percent.
    grid=False: the field's pole chain is not wired to the base (p.field_pole is its last pole);
    trunk=False: no trunk (the goals only aim the collector; p.field_collector is its tile)."""
    found = wells(p.world, box)
    p.phase = phase_power
    jacks = [((x, y), p.machine("pumpjack", x - 1, y - 1, dir="north")) for (x, y), _ in found]
    jacks = [(w, n) for w, n in jacks if n is not None]
    # The collector: the free tile nearest the middle of the field, on the side of the goals.
    cx = sum(w[0] for w, _ in jacks) / len(jacks)
    cy = sum(w[1] for w, _ in jacks) / len(jacks)
    gx = sum(g[0] for g in goals) / len(goals)
    gy = sum(g[1] for g in goals) / len(goals)
    # Power: a pole beside each pumpjack, chained from the nearest pole of the base.
    p.phase = phase_power
    last = None
    for (x, y), n in sorted(jacks, key=lambda j: -abs(j[0][0] - gx) - abs(j[0][1] - gy)):
        spots = [(x + dx, y + dy) for dx in (-2, -1, 0, 1, 2) for dy in (-2, -1, 0, 1, 2) if max(abs(dx), abs(dy)) == 2]
        spots = [t for t in spots if p._can(*t)]
        if not spots:
            p.problems.append(f"no room for a pole beside the pumpjack at {x},{y}")
            continue
        ref = last or (gx, gy)
        here = min(spots, key=lambda t: abs(t[0] - ref[0]) + abs(t[1] - ref[1]))
        p.add("small-electric-pole", *here)
        if last is not None:
            p.wire(last, here)
        last = here
    p.field_pole = last
    if grid and last is not None:
        p.wire(p.nearest_pole(*last), last)
    p.phase = phase_pipes
    spots = [(x, y) for x in range(box[0], box[2] + 1) for y in range(box[1], box[3] + 1)
             if p.can_pipe((x, y), "crude-oil")
             and all(p.can_pipe((x + dx, y + dy), "crude-oil") for dx, dy in STEP.values())]
    collector = min(spots, key=lambda t: math.hypot(t[0] - cx, t[1] - cy) + 0.3 * math.hypot(t[0] - gx, t[1] - gy))
    p.lay_pipe(collector, "crude-oil")
    p.field_collector = collector
    for (x, y), n in sorted(jacks, key=lambda j: abs(j[0][0] - collector[0]) + abs(j[0][1] - collector[1])):
        aim = p.network_goals("crude-oil", near=collector, limit=40, box=(collector[0] - 8, collector[1] - 8, collector[0] + 8, collector[1] + 8))
        e = p.entities[n]
        # Turn the pumpjack so its outlet (in front of one corner) is nearest the collector.
        best = None
        for d in DIRS:
            e["dir"] = d
            (tile, into, _), = p.ports(n)
            if p.can_pipe(tile, "crude-oil") or p.can_ptg(tile, "crude-oil", into):
                dist = abs(tile[0] - collector[0]) + abs(tile[1] - collector[1])
                if best is None or dist < best[0]:
                    best = (dist, d)
        if best is None:
            p.problems.append(f"pumpjack at {x},{y}: no free outlet")
            continue
        for d in DIRS:  # forget the ports recorded for the other directions
            for _, tile, dd, _, _ in connections(dict(e, dir=d)):
                p.port.pop((tile[0] + STEP[dd][0], tile[1] + STEP[dd][1]), None)
        e["dir"] = best[1]
        (tile, into, _), = p.ports(n)
        p.port[tile] = ("crude-oil", into)
        p.connect((tile, into), aim, "crude-oil", margin=10, ug_cost=4)  # plain pipes in the field: others can join
    if not trunk:
        return len(jacks), sum(yld for _, yld in found)
    # The trunk leaves the collector network from its side nearest the goals.
    starts = sorted(p.network_goals("crude-oil", box=(collector[0] - 8, collector[1] - 8, collector[0] + 8, collector[1] + 8)).items(),
                    key=lambda g: abs(g[0][0] - gx) + abs(g[0][1] - gy))
    (s, into), = starts[:1]
    p.connect((s, into), goals, "crude-oil", margin=40, penalty=penalty)
    return len(jacks), sum(yld for _, yld in found)


def offshore_spots(p, near):
    """Shore tiles for an offshore pump, nearest `near` first: [(pump tile, facing, outlet tile)].
    The pump stands on land with water on the 3x2 tiles in front of it (its prototype's
    tile rule) and its outlet on the land tile behind it."""
    out = []
    for (wx, wy) in p.world.water:
        for d in DIRS:
            fx, fy = STEP[d]
            land = (wx - fx, wy - fy)
            back = (land[0] - fx, land[1] - fy)
            if land in p.world.water or not p._can(*land) or not p._can(*back):
                continue
            rx, ry = -fy, fx
            front = [(land[0] + a * fx + b * rx, land[1] + a * fy + b * ry) for a in (1, 2) for b in (-1, 0, 1)]
            if all(t in p.world.water for t in front):
                out.append((land, d, back))
    out = sorted(set(out), key=lambda s: abs(s[2][0] - near[0]) + abs(s[2][1] - near[1]))
    return out


# --- the stages ---------------------------------------------------------------------------

# Refinery block: refineries in a row facing north, chemical plants west of them.
REF_Y = -136                  # top row of the refineries and chemical plants
REFINERIES = [74, 80]         # basic oil processing now
REFINERIES_LATER = []         # no room east: defense-2-factory has turrets at x = 86..94 (see docs/oil.md)
PLASTIC = [70, 66]            # chemical plants on plastic-bar
SULFUR = 62                   # chemical plant on sulfur (westmost: the gas header ends at it)
CRUDE_ROW = REF_Y + 6         # crude header below the refineries
GAS_ROW = REF_Y - 2           # petroleum gas header above refineries and plants
WATER_ROW = REF_Y + 8         # later: water header for advanced processing and cracking
BUS_PLASTIC = (35, -139)      # where the plastic lane of the bus starts (next free lane)
BUS_SULFUR = (38, -140)       # and the sulfur lane
EAST_FIELD = (160, -30, 190, -10)


def stage(name, fn):
    return FluidPlan(name, fn.__doc__)


CHEMISTRY = ("chemical-plant", "inserter", "long-handed-inserter", "fast-inserter", "transport-belt", "underground-belt",
             "splitter", "electric-mining-drill")


def oil_refinery():
    """Refinery block, laid out as one and saved as two plans: oil-refinery (2 refineries on basic oil processing, crude and gas headers, poles; needs oil-processing) and oil-chemistry (2 chemical plants on plastic, 1 on sulfur, coal drills, belts to the bus; needs plastics and sulfur-processing)."""
    p = FluidPlan("oil-refinery", "Refinery block: 2 refineries on basic oil processing, the crude and gas headers, poles (oil-chemistry adds the chemical plants).",
                  replaces=["oil-chemistry"])
    y = REF_Y
    p.phase = 0
    refs = [p.machine("oil-refinery", x, y, recipe="basic-oil-processing") for x in REFINERIES]
    plastic = [p.machine("chemical-plant", x, y, recipe="plastic-bar") for x in PLASTIC]
    sulfur = p.machine("chemical-plant", SULFUR, y, recipe="sulfur")
    # Poles: one in each gap of the inserter row, one between the refineries.
    for x in [SULFUR - 1] + [px - 1 for px in reversed(PLASTIC)] + [PLASTIC[0] + 3]:
        p.add("small-electric-pole", x, y + 3)
    for x in REFINERIES[1:]:
        p.add("small-electric-pole", x - 1, y + 2)
    p.wire(p.nearest_pole(SULFUR - 1, y + 3), (SULFUR - 1, y + 3))
    p.phase = 1
    # Crude header under the refineries (long enough for the two later ones), stubs up.
    last = max(REFINERIES + REFINERIES_LATER) + 3
    p.line((REFINERIES[0] + 3, CRUDE_ROW), (last, CRUDE_ROW), "crude-oil")
    for n in refs:
        (tile, _, _), = p.ports(n, "crude-oil")
        p.lay_pipe(tile, "crude-oil")
    # Gas header over everything, from the last refinery's outlet to the sulfur plant's gas inlet.
    (s_gas, _, _), = p.ports(sulfur, "petroleum-gas")
    p.line((REFINERIES[-1] + 4, GAS_ROW), (s_gas[0], GAS_ROW), "petroleum-gas")
    for n in refs + plastic + [sulfur]:
        for tile, _, f in p.ports(n, "petroleum-gas"):
            p.lay_pipe(tile, "petroleum-gas")
    # Items: coal in and plastic out on the south side, sulfur out.
    p.phase = 2
    for x in PLASTIC:
        p.add("inserter", x + 1, y + 3, drop="north")              # coal from the near belt
        p.add("long-handed-inserter", x, y + 3, drop="south")      # plastic to the far belt
    # Sulfur: blue 0.25/s + the sulfuric acid of yellow 0.54/s is all a plain inserter moves.
    p.add("fast-inserter", SULFUR + 1, y + 3, drop="south")       # sulfur to the near belt
    coal_turn = (PLASTIC[0] + 3, y + 4)
    p.belt([(coal_turn[0] - 1, y + 4), (PLASTIC[-1], y + 4)])       # coal runs west along the plants
    p.belt([(PLASTIC[0] + 2, y + 5), (SULFUR, y + 5)])              # plastic runs west
    p.belt([(SULFUR + 1, y + 4), (SULFUR, y + 4)])                  # sulfur starts under its plant
    # Products to the bus: plastic first (it ends further south and west), then sulfur.
    p.phase = 3
    p.route((SULFUR - 1, y + 5), (BUS_PLASTIC[0] + 1, BUS_PLASTIC[1]), last="west")
    p.add("transport-belt", *BUS_PLASTIC, dir="north")
    p.route((SULFUR - 1, y + 4), (BUS_SULFUR[0] + 1, BUS_SULFUR[1]), last="west")
    p.add("transport-belt", *BUS_SULFUR, dir="north")
    # Coal: four drills on the north end of the coal patch, a belt up to the plants.
    p.phase = 4
    drills, end = p.mine_band("coal", -47, 36, 43, flow="east")
    p.route((end[0] + 1, end[1]), coal_turn, last="west")
    p.wire(p.nearest_pole(end[0] + 1, end[1] - 1), (end[0] + 1, end[1] - 1))
    chem_ports = {t for n in plastic + [sulfur] for t, _, _ in p.ports(n)}
    q = split(p, "oil-chemistry", "Chemistry of the refinery block: 2 chemical plants on plastic, 1 on sulfur, "
              "4 coal drills and a belt to them, plastic and sulfur belts to the bus (lanes x = 35 and 38).",
              lambda e, t: e["item"] in CHEMISTRY or t in chem_ports or (e["item"] == "small-electric-pole" and t[1] > CRUDE_ROW))
    return [p, q]


def split(p, name, description, moves):
    """Move the entities for which moves(entity, top-left tile) holds into a new plan."""
    import copy
    q = copy.copy(p)
    q.name, q.description = name, description
    keep, move = [], []
    for e, o in zip(p.entities, p.order):
        w, h = p.size(e["item"], e.get("dir", "north"))
        (move if moves(e, (round(e["x"] - w / 2), round(e["y"] - h / 2))) else keep).append((e, o))
    for plan, part in ((p, keep), (q, move)):
        plan.entities = [e for e, _ in part]
        plan.order = [o for _, o in part]
        plan.tiles = {t: i for i, e in enumerate(plan.entities) for t in footprint(e)}
        plan.replaces = []
    return q


def oil_east():
    """East oil field: pumpjacks on the 4 wells at (167..180, -24..-16), power, crude pipe to the refinery block."""
    p = stage("oil-east", oil_east)
    goals = p.network_goals("crude-oil", foreign=True,
                            box=(REFINERIES[0], CRUDE_ROW, max(REFINERIES + REFINERIES_LATER) + 3, CRUDE_ROW))
    # Keep the trunk out of the north-east, where the nest at (108, -147) is: along the
    # defended ground south and west of it instead.
    n, total = pumpjack_field(p, EAST_FIELD, goals, penalty=lambda t: 1.0 if t[0] > 90 and t[1] < -40 else 0)
    p.description += f" ({n} pumpjacks, {total}% = {total / 10:.1f} crude/s now)"
    return p


def oil_water():
    """Water: an offshore pump on the lake shore and a pipe to the refinery block (sulfur now, advanced processing later)."""
    p = stage("oil-water", oil_water)
    target = (SULFUR, REF_Y - 1)  # the sulfur plant's water inlet
    for land, d, back in offshore_spots(p, target)[:1]:
        p.machine("offshore-pump", *land, dir=d)
        p.connect((back, d), {target: "south"}, "water", margin=30)
    return p


CHEM_Y = REF_Y - 13           # later: chemical plants of the advanced stage (rows -149..-147, facing north)
LUBE_X, HEAVY_CRACK_X, LIGHT_CRACK_X, SOLID_FUEL_X = 57, 64, [71, 78], 85   # pitch 7: room for a riser and a pole


def _dive(p, x, y1, y2, fluid):
    """A vertical pipe-to-ground pair from (x, y1) to (x, y2): normal sides facing away from each other."""
    d = "south" if y2 > y1 else "north"
    p.lay_pipe((x, y1), fluid, "pipe-to-ground", OPPOSITE[d])
    p.lay_pipe((x, y2), fluid, "pipe-to-ground", d)
    for y in range(min(y1, y2) + 1, max(y1, y2)):
        p.dive[(x, y)].add("y")


# Taps other plans take off our product belts: {plan: [(belt centre replaced, splitter top-left,
# facing, output priority)]}. A west-facing splitter's left output is the south one, right the north.
TAPS = {
    # v2-feed-sulfur-1 (cellfeed) starts at (54,-133), north of the sulfur belt: the cell first.
    "oil-advanced": [((55.5, -131.5), (55, -133), "west", "right")],
    # v2-feed-plastic-1 (cellfeed) starts at (49,-118), south of the plastic belt: the cell first.
    "oil2-plastic": [((50.5, -118.5), (50, -119), "west", "left")],
}
SPLITTER_OF = {"transport-belt": "splitter", "fast-transport-belt": "fast-splitter", "express-transport-belt": "express-splitter"}


def apply_taps(p):
    """Put TAPS[p.name] into plan p: each named belt becomes a splitter with output priority
    (the builder swaps a standing belt for a splitter; crew.lua sets the priority)."""
    for belt, (x, y), facing, prio in TAPS.get(p.name, []):
        w, h = p.size("splitter", facing)
        centre = (x + w / 2, y + h / 2)
        if any(e["item"] in SPLITTER_OF.values() and (e["x"], e["y"]) == centre for e in p.entities):
            continue
        hit = [i for i, e in enumerate(p.entities) if e["item"] in SPLITTER_OF and (e["x"], e["y"]) == belt]
        if not hit:
            p.problems.append(f"tap: no belt of {p.name} at {belt}")
            continue
        i = hit[0]
        item, phase = SPLITTER_OF[p.entities[i]["item"]], p.order[i]
        del p.entities[i], p.order[i]
        p.tiles = {t: n for n, e in enumerate(p.entities) for t in footprint(e)}
        cells = [(x + a, y + b) for a in range(w) for b in range(h)]
        if any(c in p.tiles for c in cells):
            p.problems.append(f"tap: splitter at {centre} overlaps the plan")
            continue
        p.entities.append({"item": item, "x": centre[0], "y": centre[1], "dir": facing, "priority": prio})
        p.order.append(phase)
        for c in cells:
            p.tiles[c] = len(p.entities) - 1


def retap(name):
    """Plan `name` as its file stands, with TAPS applied: for a plan whose generator cannot run
    any more (its sources were built over) or whose routes would change on today's map."""
    data = json.loads((PLANS / f"{name}.json").read_text(encoding="utf-8"))
    p = FluidPlan(name, data.get("description", ""), replaces=data.get("replaces", []))
    p.entities = data["entities"]
    p.order = [0] * len(p.entities)
    p.tiles = {t: n for n, e in enumerate(p.entities) for t in footprint(e)}
    apply_taps(p)
    return p


def oil_advanced():
    """Later version of the refinery block (replaces oil-refinery and oil-chemistry): advanced oil processing, water/heavy/light headers, cracking, lubricant, solid fuel."""
    if not all((PLANS / f"{n}.json").exists() for n in ("oil-refinery", "oil-chemistry")):
        # oil-refinery and oil-chemistry were built over and their files removed: the plan
        # file is its own source now; only the taps are applied to it.
        return retap("oil-advanced")
    p = FluidPlan("oil-advanced", oil_advanced.__doc__, replaces=["oil-refinery", "oil-chemistry"])
    # Everything of oil-refinery and oil-chemistry as it is, the refineries switched to advanced processing.
    old = [e for n in ("oil-refinery", "oil-chemistry") for e in json.loads((PLANS / f"{n}.json").read_text(encoding="utf-8"))["entities"]]
    for e in old:
        w, h = p.size(e["item"], e.get("dir", "north"))
        x, y = round(e["x"] - w / 2), round(e["y"] - h / 2)
        extra = {k: v for k, v in e.items() if k not in ("item", "x", "y")}
        if e["item"] == "oil-refinery":
            extra["recipe"] = "advanced-oil-processing"
        if e["item"] in PIPES:
            p.lay_pipe((x, y), e["fluid"], e["item"], e.get("dir", "north"))
        elif PROTOS.entity(e["item"])["fluidboxes"]:
            p.machine(e["item"], x, y, **extra)
        else:
            p.add(e["item"], x, y, **extra)
    y = REF_Y
    p.phase = 5
    refs = [n for n in p.machines if p.entities[n]["item"] == "oil-refinery"]
    # Headers: water under the crude header; heavy and light over the gas header, long
    # enough for the chemical plants' risers.
    heavy_row, light_row = GAS_ROW - 2, GAS_ROW - 4
    p.line((REFINERIES[0] + 1, WATER_ROW), (REFINERIES[-1] + 1, WATER_ROW), "water")
    p.line((LUBE_X + 4, heavy_row), (REFINERIES[-1], heavy_row), "heavy-oil")
    p.line((HEAVY_CRACK_X, light_row), (SOLID_FUEL_X + 4, light_row), "light-oil")
    for n in refs:
        (t, _, _), = p.ports(n, "heavy-oil")
        _dive(p, t[0], t[1], heavy_row + 1, "heavy-oil")       # under the gas header
        (t, _, _), = p.ports(n, "light-oil")
        _dive(p, t[0], t[1], light_row + 1, "light-oil")       # under gas and heavy
        (t, into, _), = p.ports(n, "water")
        p.connect((t, into), p.network_goals("water", near=t, limit=20), "water", margin=6)
    # The water header joins the water pipe that feeds the sulfur plant.
    (wt, _, _), = p.ports([n for n in p.machines if p.entities[n].get("recipe") == "sulfur"][0], "water")
    p.connect(((REFINERIES[0] + 1, WATER_ROW + 1), "north"),
              p.network_goals("water", near=wt, limit=20, foreign="only"), "water", margin=15)
    # Chemical plants facing north: water from a pipe-to-ground chain on top, oil down a riser
    # beside each plant into its header, products down into theirs.
    cy = CHEM_Y
    plants = {}
    for recipe, x in [("lubricant", LUBE_X), ("heavy-oil-cracking", HEAVY_CRACK_X)] + \
            [("light-oil-cracking", x) for x in LIGHT_CRACK_X] + [("solid-fuel-from-light-oil", SOLID_FUEL_X)]:
        plants[x] = p.machine("chemical-plant", x, cy, recipe=recipe)
        p.add("small-electric-pole", x + 3, cy + 1)
    p.wire((SOLID_FUEL_X + 3, cy + 1), (REFINERIES[-1] - 1, y + 2))
    p.phase = 6
    crackers = [HEAVY_CRACK_X] + LIGHT_CRACK_X
    for x in crackers:
        oil = "heavy-oil" if x == HEAVY_CRACK_X else "light-oil"
        p.lay_pipe((x, cy - 1), "water")                       # water inlet (left)
        p.lay_pipe((x, cy - 2), "water")                       # on the water chain
        for t in [(x + 2, cy - 1), (x + 3, cy - 1)] + [(x + 4, yy) for yy in range(cy - 1, light_row - 1)]:
            p.lay_pipe(t, oil)                                 # oil inlet (right) and its riser
        if oil == "heavy-oil":
            _dive(p, x + 4, light_row - 1, heavy_row - 1, oil)  # under the light header
        else:
            p.lay_pipe((x + 4, light_row - 1), oil)
        if x == HEAVY_CRACK_X:                                 # light oil out, down into its header
            for yy in range(cy + 3, light_row):
                p.lay_pipe((x, yy), "light-oil")
        else:                                                  # gas out, under light and heavy
            _dive(p, x, cy + 3, GAS_ROW - 1, "petroleum-gas")
    # Water chain over the crackers: a plain pipe above each water inlet, pairs between.
    for a, b in zip(crackers, crackers[1:]):
        p.lay_pipe((a + 1, cy - 2), "water", "pipe-to-ground", "west")
        p.lay_pipe((b - 1, cy - 2), "water", "pipe-to-ground", "east")
        for xx in range(a + 2, b - 1):
            p.dive[(xx, cy - 2)].add("x")
    p.connect(((crackers[0] - 1, cy - 2), "east"),
              p.network_goals("water", foreign=True, box=(-10 ** 6, cy + 3, 10 ** 6, 10 ** 6)), "water", margin=25)
    # Lubricant: heavy oil in, lubricant into a tank west of the plant (the electric-engine row
    # takes it from there). Solid fuel: light oil in, an inserter into a chest for now.
    tank = p.machine("storage-tank", LUBE_X - 6, cy, fluid="lubricant")
    for x, f in ((LUBE_X, "heavy-oil"), (SOLID_FUEL_X, "light-oil")):
        (t, into, _), = p.ports(plants[x], f)
        p.connect((t, into), p.network_goals(f, near=t, limit=60), f, margin=15)
    (t, into, _), = p.ports(plants[LUBE_X], "lubricant")
    p.connect((t, into), {tt: i for tt, i, _ in p.ports(tank)}, "lubricant", margin=8)
    p.add("inserter", SOLID_FUEL_X + 1, cy + 3, drop="south")
    p.add("iron-chest", SOLID_FUEL_X + 1, cy + 4)
    apply_taps(p)
    return p


NEEDS_LUA = r'''
local names = helpers.json_to_table([==[%s]==])
local f = game.forces.player
local unlock = {}
for tname, t in pairs(f.technologies) do
  for _, e in pairs(t.prototype.effects) do
    if e.type == "unlock-recipe" then unlock[e.recipe] = tname end
  end
end
local out = {}
for _, n in ipairs(names) do
  local r = f.recipes[n]
  local t = unlock[n] and f.technologies[unlock[n]]
  out[n] = {enabled = r and r.enabled or false, tech = unlock[n], researched = t and t.researched or false,
            power = prototypes.entity[n] and prototypes.entity[n].energy_usage and prototypes.entity[n].energy_usage * 60 or 0}
end
rcon.print(helpers.table_to_json(out))
'''


def needs(name):
    """What the game must have researched before plan `name` can be built (read-only query):
    [(recipe, technology, researched)], and the plan's electric load in kW."""
    from . import rcon
    data = json.loads((PLANS / f"{name}.json").read_text(encoding="utf-8"))
    items = sorted({e["item"] for e in data["entities"]})
    recipes = sorted({e["recipe"] for e in data["entities"] if e.get("recipe")})
    got = json.loads(rcon.lua(NEEDS_LUA % json.dumps(items + recipes)).strip())
    load = sum(got[e["item"]]["power"] for e in data["entities"]
               if e["item"] in got and (PROTOS.entity(e["item"]) or {}).get("electric")) / 1000
    return [(n, got[n].get("tech"), got[n]["enabled"]) for n in items + recipes], load


STAGES = {"oil-refinery": oil_refinery, "oil-east": oil_east, "oil-water": oil_water, "oil-advanced": oil_advanced}


def main():
    args = sys.argv[1:]
    if not args:
        for name, fn in STAGES.items():
            print(f"{name:14} {fn.__doc__}")
        return
    if args[0] == "protos":
        CACHE.unlink(missing_ok=True)
        register_sizes(OIL_ITEMS)
        print(CACHE)
        return
    if args[0] == "needs":
        for name in args[1:]:
            rows, load = needs(name)
            print(f"{name}: {load:.0f} kW at full load")
            for n, tech, ok in rows:
                print(f"  {n:28} {'ok' if ok else 'needs ' + str(tech)}")
        return
    if args[0] == "check":
        sys.exit(1 if check(args[1:]) else 0)
    if args[0] == "taps":
        # bin/oil taps [PLAN...]: put TAPS into the plan files as they stand (no re-routing).
        for name in args[1:] or list(TAPS):
            p = retap(name)
            if p.problems:
                raise SystemExit(f"{name}: " + "; ".join(p.problems))
            print(p.save(), len(p.entities), "entities")
            check([name])
        return
    if args[0] in ("fields", "field", "all-fields", "tie"):
        from . import oil_fields
        return oil_fields.main(args)
    for name in (STAGES if args[0] == "all" else [args[0]]):
        made = STAGES[name]()
        for plan in made if isinstance(made, list) else [made]:
            if plan.problems:
                print(plan.draw())
                raise SystemExit(f"{plan.name}: cannot lay this out:\n  " + "\n  ".join(plan.problems))
        for plan in made if isinstance(made, list) else [made]:
            if "-q" not in args:
                print(plan.draw())
            path = plan.save()
            print(path, len(plan.entities), "entities:", plan.bill())
        for plan in made if isinstance(made, list) else [made]:
            check([plan.name])
