"""Guards: mistakes found by rule before a human sees them on the stream (docs/guards.md).

  bin/lint                  every queued plan: the existing offline checkers plus the rules below,
                            one line per finding: level, rule, plan, position, text, => the command
  bin/lint PLAN ...         only these plans (checked against the queue; also runs `bin/oil check`)
  bin/lint --all            every plan file, queued or not
  bin/lint --json           the findings as JSON
  bin/lint --rule ID,ID     only these rules          bin/lint --rules   the list of rules
  bin/lint --errors         errors only               exit status 1 when there is an error
  bin/lint -v               every finding (default: two per rule and plan, the rest counted)

Design time (`lint`): offline. Reads plans/, config/, runtime/world.db and the prototype caches
(runtime/prototypes.json, runtime/ratio-cache.json); never RCON, never writes. Every speed
(inserters, belts, machines) comes from those caches.

Run time (`runtime(state, status)`): one cheap pass for the director, from world.db, the plan
files and the tail of runtime/logs/director.log; no RCON. What it finds goes to
runtime/attention.json (source "guards") with the command to run, and leaves when it is over.

`gate(names)`: the fast rules that need no flow model, for the scheduler: {plan: [reasons]}.

Levels: E error (the plan cannot work or cannot be built: exit 1), W warning, I worth knowing.
Rules marked `heuristic` in RULES estimate; the others are exact for what the files say.
"""
import contextlib
import json
import math
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict

from .paths import ROOT, RUNTIME

PLANS = ROOT / "plans"
QUEUE = ROOT / "config" / "build-queue.json"
GRAPH = ROOT / "config" / "plan-graph.json"
PINS = ROOT / "config" / "queue-pins.json"
DEPOTS = ROOT / "config" / "depots.json"
ACCEPT = ROOT / "config" / "lint-accept.json"   # optional: [{"rule", "match", "why"}]
RATIO = RUNTIME / "ratio-cache.json"
LOG = RUNTIME / "logs" / "director.log"
AUTO = RUNTIME / "autopilot.json"
LINT_OUT = RUNTIME / "lint.json"

DIRS = ("north", "east", "south", "west")
BELTS = ("transport-belt", "fast-transport-belt", "express-transport-belt", "underground-belt",
         "fast-underground-belt", "express-underground-belt", "splitter", "fast-splitter", "express-splitter")
TIERS = [["transport-belt", "fast-transport-belt", "express-transport-belt"],
         ["underground-belt", "fast-underground-belt", "express-underground-belt"],
         ["splitter", "fast-splitter", "express-splitter"],
         ["inserter", "fast-inserter", "bulk-inserter"],
         ["assembling-machine-1", "assembling-machine-2", "assembling-machine-3"],
         ["stone-furnace", "steel-furnace"], ["wooden-chest", "iron-chest", "steel-chest"],
         ["small-electric-pole", "medium-electric-pole"]]
TIER = {name: n for n, row in enumerate(TIERS) for name in row}
CLEARED = ("tree", "fish", "corpse", "character", "character-corpse", "item-entity", "resource")   # no obstacle for a builder
NATURAL = {"wood"}                 # builders get it by felling
ITEMS_PER_LANE_TILE = 4            # a belt lane holds 4 items a tile (the game's spacing, no prototype says it)
TIGHT = 0.95                       # a row below this share of its recipe speed is reported
RADAR_DEEP = 8                     # tiles inside the outline from where a radar is "in the factory"

RULES = {  # id: (level, heuristic, what it checks)
    "plan-file": ("E", False, "a file in plans/ that is empty, does not parse, has no entities, or a queue entry without a file"),
    "git-plans": ("E", False, "plan files git tracks that are missing or empty in the working tree (a generator is rewriting them: do not `git add -A` now)"),
    "plan-sanity": ("E", False, "coordinates off the half-tile grid or off the entity's own parity, unknown items or recipes, bad directions, two entities on one spot"),
    "queue-graph": ("W", False, "a queued plan without a plan-graph entry, a plan-graph entry without a file, a buildable entry nobody queues"),
    "needs-order": ("E", False, "a `needs` of a queued plan that neither stands nor is queued before it; a queued plan whose research is missing"),
    "gate": ("E", False, "an item the builders of a queued plan need, cannot hand-craft, the depots do not hold and nothing delivers to a depot"),
    "overlap": ("E", False, "two queued plans put different things on one tile"),
    "occupied": ("E", False, "something else stands (another type, another owner, a cliff, water) where a plan builds"),
    "nest": ("E", False, "an unbuilt entity of a queued plan inside a known nest's circle (agent/safepath.py): its builder walks into the nest's guards"),
    "pole-island": ("E", False, "plan poles that reach the powered network through no standing or queued pole"),
    "power-order": ("W", False, "plan poles that get power only once a plan queued later stands"),
    "unpowered": ("E", False, "an electric entity in no pole's supply area"),
    "standing-island": ("W", True, "standing poles within no wire reach of the network that has the generators (wires are assumed wherever poles are in reach)"),
    "consumer": ("E", False, "a machine, furnace, boiler or lab that no belt, inserter or chest delivers an ingredient to"),
    "producer": ("W", False, "a machine or furnace nothing takes the product from; a belt that ends carrying items"),
    "loose-end": ("E", False, "an inserter or drill with nothing to pick from or drop to; an underground belt without exit; a belt laid two ways"),
    "empty-belt": ("W", False, "a belt nothing is ever put on; a belt run that carries more than two items"),
    "inserter-throughput": ("W", True, "a machine whose inserters move less than its recipe takes or makes at full speed (60 x rotation x hand size)"),
    "row-feed": ("W", True, "a belt run whose sources (inserters, drills) bring less of an item than the machines on it take at full speed: the last machines starve"),
    "belt-throughput": ("W", True, "a belt run without splitters that is asked for more than its lanes carry"),
    "defence-inside": ("W", False, "turrets and radars, planned or standing, inside the factory outline (agent/perimeter.py)"),
    "integrate-links": ("E", False, "bin/integrate: a declared handover of config/interfaces.json the plans do not make"),
    "integrate-lanes": ("W", False, "bin/integrate: a shared lane whose declared supply is below the declared demand"),
    "integrate-fluids": ("E", False, "bin/integrate: fluid networks (mixed fluids, a consumer without source)"),
    "integrate-chests": ("I", False, "bin/integrate: chests that are filled once or by hand"),
    "integrate-graph": ("W", False, "bin/integrate: a plan takes from a plan it does not `need` in plan-graph.json"),
    "tidy-walk": ("E", False, "bin/tidy walk: an entity no builder can reach a standing spot for once everything queued stands"),
    "tidy-pocket": ("W", False, "bin/tidy walk: an enclosed pocket with room to stand in that the plan helps to close"),
    "oil-check": ("E", False, "bin/oil check (only with `bin/lint PLAN`): overlaps, fluids and power of one plan against all plan files"),
    "weak-tier": ("W", False, "an unbuilt assembler or furnace below the best researched tier (an error in a plan nothing of stands yet); belts and inserters below their need are belt-throughput, inserter-throughput and lane-capacity"),
    "lane-capacity": ("E", False, "furnace output inserters load one belt lane beyond its rate (agent/smelting.lane_overloads)"),
    "lint": ("W", False, "a checker that could not run (missing cache, unreadable database)"),
}
# weak-tier: the chains (by their first member) whose best researched tier is always worth it
# (fewer machines for the same input). Belts, inserters and poles are chosen by need, never
# flagged for merely not being the best.
MACHINE_TIERS = ("stone-furnace", "assembling-machine-1")
GATE_RULES = ("plan-file", "plan-sanity", "overlap", "occupied", "nest", "pole-island", "unpowered")
ORDER = {"E": 0, "W": 1, "I": 2}


def finding(rule, plan, text, x=None, y=None, fix="", level=None):
    return {"rule": rule, "level": level or RULES[rule][0], "plan": plan or "-", "x": x, "y": y, "text": text, "fix": fix}


def _json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def half(v):
    return round(v * 2)


# Generators agent/autopilot.py GENERATORS does not list (the director cannot heal these plans).
OTHER_GENERATORS = [(r"military-.+", "bin/military"), (r"(mall|robots)-.+", "bin/robots"), (r"v2-.+", "bin/scale"), (r"radar-2-.+", "bin/atlas radar --write"),
                    (r"defense-ring-.+", "bin/perimeter ring"), (r"stone-(link|north)", "bin/links"),
                    (r"power2-.+|power-link", "bin/power2"), (r".+-guard", "bin/outposts"), (r"ammo-depot", "bin/quartermaster depot"),
                    (r"builder-.+", "bin/supply"), (r"defense-.+", "bin/defense"), (r"rail-.+", "bin/rail")]


def fix_for(name):
    """The command that rewrites a plan: its generator (agent/autopilot.py GENERATORS), else
    the tool that owns the family, else the check that shows the problem in the game."""
    try:
        from . import autopilot
        g = autopilot.generator(name)
    except Exception:
        g = None
    if g:
        return " ".join(g[0])
    tool = next((t for pattern, t in OTHER_GENERATORS if re.fullmatch(pattern, name or "")), None)
    return f"{tool} (regenerate {name}; not in autopilot GENERATORS)" if tool else f"bin/build check plans/{name}.json --partial (no generator known)"


@contextlib.contextmanager
def offline():
    """No RCON inside: the prototype cache answers what it has (unknown = None, nothing is
    written) and `rcon.lua` refuses. For one-shot commands (bin/lint), not for the director."""
    from . import oil, rcon

    def need(entities=(), recipes=()):
        for e in entities:
            oil.PROTOS.data["entities"].setdefault(e, None)
        for r in recipes:
            if r:
                oil.PROTOS.data["recipes"].setdefault(r, None)

    def refuse(*a, **k):
        raise ConnectionError("bin/lint is offline: no RCON")

    saved = oil.PROTOS.need, rcon.lua, {k: dict(v) for k, v in oil.PROTOS.data.items()}
    oil.PROTOS.need, rcon.lua = need, refuse
    try:
        yield
    finally:
        del oil.PROTOS.need            # back to the class's method
        rcon.lua = saved[1]
        oil.PROTOS.data.clear()
        oil.PROTOS.data.update(saved[2])


# --- everything the design rules read --------------------------------------------------------

class Design:
    """The plan files, the queue, the graph, the local map and the prototype caches. Tests build
    one by hand; `Design.load()` reads the project."""

    def __init__(self, plans=None, queue=None, graph=None, protos=None, recipes=None, speeds=None,
                 standing=None, water=(), depots=(), depot=None, world=None, bad=None, scope=None, model=None,
                 nests=None, enabled=None):
        self.plans = dict(plans or {})                    # name -> plan data
        self.nests = list(nests or [])                    # [(x, y, clearance)] agent/safepath.py
        self.bad = dict(bad or {})                        # file name -> why it is no plan
        self.queue = [n for n in (queue if queue is not None else self.plans)]
        self.graph = graph or {"plans": {}}
        self.protos = protos if protos is not None else {}   # item -> {type, w, h, electric, supply, wire} or None
        self.recipes = recipes or {}                      # name -> {"seconds", "in": {item: n}, "out": {item: n}}
        self.speeds = speeds or {"machines": {}, "inserters": {}, "belts": {}, "drill": 0}
        # what stands: [(name, type, x, y, x1, y1, x2, y2, force)]
        self.standing = list(standing or [])
        self.water = set(water)
        self.depots = list(depots)                        # config/depots.json
        self.depot = Counter(depot or {})                 # what the depot chests hold
        self.world = world                                # schedule.World or None
        self.enabled = set(enabled or ())                 # recipes the force has (the game's recipe table)
        self.scope = list(scope) if scope is not None else self._live(self.queue)
        self._model = model
        self.notes = []                                   # checkers that could not run
        self._index()

    def _live(self, names):
        """The names with a file, later versions in place of the plans they replace."""
        names = [n for n in dict.fromkeys(names) if n in self.plans]
        gone = {r for n in names for r in self.plans[n].get("replaces", [])}
        return [n for n in names if n not in gone]

    def _index(self):
        self.at = {(half(r[2]), half(r[3])): r for r in self.standing}      # centre -> row
        self.tiles = {}                                                     # tile -> row (what blocks a builder)
        for r in self.standing:
            if r[1] in CLEARED:
                continue
            for tx in range(math.floor(r[4] + 0.05), math.ceil(r[6] - 0.05)):
                for ty in range(math.floor(r[5] + 0.05), math.ceil(r[7] - 0.05)):
                    self.tiles[(tx, ty)] = r
        self.owned = defaultdict(list)                                      # centre -> plans that build there
        for name, plan in self.plans.items():
            for e in plan.get("entities", []):
                if isinstance(e, dict) and isinstance(e.get("x"), (int, float)) and isinstance(e.get("y"), (int, float)):
                    self.owned[(half(e["x"]), half(e["y"]))].append((name, e["item"]))

    # --- prototypes
    def proto(self, item):
        return self.protos.get(item)

    def size(self, e):
        p = self.proto(e["item"])
        w, h = (p["w"], p["h"]) if p else (1, 1)
        return (h, w) if e.get("dir") in ("east", "west") else (w, h)

    def cells(self, e):
        w, h = self.size(e)
        x, y = round(e["x"] - w / 2), round(e["y"] - h / 2)
        return [(x + i, y + j) for i in range(w) for j in range(h)]

    def kind(self, e):
        p = self.proto(e["item"])
        return p["type"] if p else None

    def owners(self, x, y, item):
        """Plans that build this thing (or another tier of it) on this centre."""
        return [n for n, i in self.owned.get((half(x), half(y)), []) if i == item or (i in TIER and TIER.get(item) == TIER[i])]

    def stands(self, e):
        """The entity, or another tier of it, stands on its spot."""
        r = self.at.get((half(e["x"]), half(e["y"])))
        return bool(r) and (r[0] == e["item"] or (r[0] in TIER and TIER.get(e["item"]) == TIER[r[0]]))

    def share(self, name):
        ents = self.plans.get(name, {}).get("entities", [])
        return sum(1 for e in ents if self.stands(e)) / len(ents) if ents else 0.0

    def inserter_rate(self, item):
        return self.speeds["inserters"].get(item)

    def lane_rate(self, item):
        return self.speeds["belts"].get(item)

    def rates(self, e):
        """({ingredient: items/s}, {product: items/s}) of a machine at full speed, or None."""
        speed, r = self.speeds["machines"].get(e["item"]), self.recipes.get(e.get("recipe"))
        if not speed or not r or not r.get("seconds"):
            return None
        crafts = speed / r["seconds"]
        return {i: a * crafts for i, a in r["in"].items()}, {i: a * crafts for i, a in r["out"].items()}

    @property
    def model(self):
        """agent/integrate.py's flow model of the scope (plus what stands on no plan's tile)."""
        if self._model is None:
            from . import integrate
            led = integrate.ledger()
            self._model = integrate.Model(self.scope, inlets={tuple(i["at"]): i["item"] for i in led.get("inlets", [])})
        return self._model

    # --- the project
    @classmethod
    def load(cls, names=None, everything=False):
        plans, bad = read_plans(PLANS)
        queue = _json(QUEUE, [])
        graph = _json(GRAPH, {"plans": {}})
        protos, recipes, speeds = read_caches()
        standing, water, world, depot = [], set(), None, Counter()
        notes = []
        try:
            from . import schedule
            world = schedule.World()
            standing = world.db.execute("select name, type, x, y, x1, y1, x2, y2, force from entity "
                                        "where type != 'tree'").fetchall()
            water = set(world.db.execute("select x, y from water"))
            depot = world.depot
            for name, r in world.recipes.items():       # the game's own table fills what the caches lack
                recipes.setdefault(name, {"seconds": r["seconds"], "in": dict(r["ing"]), "out": dict(r["makes"])})
        except Exception as error:
            notes.append(finding("lint", "-", f"runtime/world.db could not be read ({error!r}): nothing is checked against what stands",
                                 fix="bin/world scan"))
        if not protos:
            notes.append(finding("lint", "-", "runtime/prototypes.json is missing: sizes and poles are unknown", fix="bin/oil check brick-1"))
        if not speeds["inserters"]:
            notes.append(finding("lint", "-", "runtime/ratio-cache.json is missing: no throughput rule runs", fix="bin/ratio fetch"))
        scope = None
        if everything:
            scope = list(plans)
        elif names:
            scope = list(queue) + [n for n in names if n not in queue]
        from . import safepath
        from .layout import enabled_recipes
        d = cls(plans, queue, graph, protos, recipes, speeds, standing, water, _json(DEPOTS, []), depot, world, bad,
                nests=safepath.load(), enabled=enabled_recipes(world) if world is not None else ())
        if scope is not None:
            d.scope = d._live(scope)
        d.notes = notes
        return d


def read_plans(folder):
    """({name: data}, {file name: why it is no plan}) of a plans/ folder."""
    plans, bad = {}, {}
    for path in sorted(folder.glob("*.json")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as error:
            bad[path.name] = f"cannot be read ({error.strerror})"
            continue
        if not text.strip():
            bad[path.name] = "is empty"
            continue
        try:
            data = json.loads(text)
        except ValueError as error:
            bad[path.name] = f"does not parse ({error})"
            continue
        if not isinstance(data, dict) or not isinstance(data.get("entities"), list):
            bad[path.name] = "has no `entities` list"
        elif not all(isinstance(e, dict) and isinstance(e.get("item"), str) and isinstance(e.get("x"), (int, float))
                     and isinstance(e.get("y"), (int, float)) and not isinstance(e.get("x"), bool) for e in data["entities"]):
            bad[path.name] = "has an entity without item, x or y"
        else:
            plans[path.stem] = data
    return plans, bad


def read_caches():
    """(protos, recipes, speeds) from runtime/prototypes.json and runtime/ratio-cache.json; the
    numbers are the game's own (read once by agent/oil.py and agent/ratio.py)."""
    from . import oil
    protos = oil.PROTOS.data["entities"]
    recipes = {}
    for name, r in oil.PROTOS.data["recipes"].items():
        if r:
            recipes[name] = {"seconds": r["energy"], "in": {i[1]: i[2] for i in r["ingredients"] if i[0] == "item"},
                             "out": {i[1]: i[2] for i in r["products"] if i[0] == "item"}}
    data = _json(RATIO, {}).get("data") or {}
    for name, r in (data.get("recipes") or {}).items():
        recipes.setdefault(name, {"seconds": r["seconds"],
                                  "in": {i[0]: i[1] for i in r["ingredients"] if (i[2] if len(i) > 2 else "item") == "item"},
                                  "out": {i[0]: i[1] for i in r["products"] if (i[2] if len(i) > 2 else "item") == "item"}})
    force = data.get("force") or {}
    hand = 1 + force.get("inserter_stack", 0)
    machines = {n: m["speed"] for n, m in (data.get("machines") or {}).items()}
    speeds = {"machines": machines,
              "inserters": {n: 60 * i["rotation"] * (hand + i.get("stack_bonus", 0)) for n, i in (data.get("inserters") or {}).items()},
              "belts": {n: s * 60 * ITEMS_PER_LANE_TILE for n, s in (data.get("belts") or {}).items()},
              "drill": machines.get("electric-mining-drill", 0) * (1 + force.get("mining_productivity", 0))}
    for tier in TIERS[1:3]:     # underground belts and splitters run at their belt's speed
        for belt, other in zip(TIERS[0], tier):
            if belt in speeds["belts"]:
                speeds["belts"].setdefault(other, speeds["belts"][belt])
    return protos, recipes, speeds


# --- rules on files and the queue -------------------------------------------------------------

def rule_plan_file(d):
    out = [finding("plan-file", name[:-5], f"plans/{name} {why}", fix=fix_for(name[:-5])) for name, why in sorted(d.bad.items())]
    for name, plan in d.plans.items():
        if not plan["entities"]:
            out.append(finding("plan-file", name, "has no entities (readers break on an empty plan)", fix=fix_for(name)))
        if plan.get("name") != name:
            out.append(finding("plan-file", name, f"is named {plan.get('name')!r} inside the file", fix=fix_for(name)))
    for name in d.queue:
        if name not in d.plans and f"{name}.json" not in d.bad:
            out.append(finding("plan-file", name, "is in config/build-queue.json but has no plan file",
                               fix=fix_for(name) + "   # or: bin/schedule queue --write"))
    return out


def rule_git_plans(d, porcelain=None, temps=None):
    """`git status --porcelain -- plans` lines: a tracked plan that is deleted in the working tree
    (or staged as deleted) would be committed as deleted by `git add -A`."""
    if porcelain is None:
        try:
            porcelain = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain", "--", "plans"],
                                       capture_output=True, text=True, timeout=20).stdout
        except (OSError, subprocess.SubprocessError):
            return []
    out = []
    for line in porcelain.splitlines():
        code, path = line[:2], line[3:].strip().strip('"')
        if "D" in code and path.endswith(".json"):
            name = path.rsplit("/", 1)[-1][:-5]
            out.append(finding("git-plans", name, f"{path} is tracked by git and {'staged as deleted' if code[0] == 'D' else 'missing in the working tree'}: "
                               "a commit now records it as deleted", fix=f"git restore --staged --worktree -- {path}   # or wait for its generator, then: {fix_for(name)}"))
    temps = [p.name for p in PLANS.glob(".*.tmp")] if temps is None else temps
    for t in temps:
        out.append(finding("git-plans", t.strip(".").split(".json")[0], f"plans/{t}: a generator is writing this plan right now",
                           fix="wait, then: git status --short plans", level="W"))
    return out


def rule_plan_sanity(d):
    out = []
    for name in d.scope:
        seen, tiles, count = {}, {}, Counter()
        for e in d.plans[name]["entities"]:
            x, y, item = e["x"], e["y"], e["item"]

            def bad(text, fix=None):
                count[text.split(":")[0]] += 1
                if count[text.split(":")[0]] <= 3:      # three of a kind say it; the count says the rest
                    out.append(finding("plan-sanity", name, f"{item} at ({x:g},{y:g}) {text}", x, y, fix or fix_for(name)))

            if (x * 2) % 1 or (y * 2) % 1:
                bad("is off the half-tile grid")
                continue
            if item not in d.protos:
                bad("unknown item: not in runtime/prototypes.json", "bin/oil check " + name + "   # reads the prototype once; if it stays unknown the name is wrong")
                continue
            if d.protos[item] is None:
                bad("unknown item: the game has no entity of that name")
                continue
            w, h = d.size(e)
            if (x * 2) % 2 != w % 2 or (y * 2) % 2 != h % 2:
                bad(f"wrong parity: a {w}x{h} entity is centred on {'a tile centre (.5)' if w % 2 else 'a tile corner (.0)'}")
            for key in ("dir", "drop"):
                if e.get(key) is not None and e[key] not in DIRS:
                    bad(f"bad direction: {key} = {e[key]!r}")
            if e.get("recipe") and e["recipe"] not in d.recipes:
                bad(f"unknown recipe: {e['recipe']}")
            k = (half(x), half(y))
            if k in seen:
                bad(f"duplicate position: also {seen[k]}")
            seen[k] = item
            if not e.get("replace"):
                for t in d.cells(e):
                    if t in tiles and tiles[t][1] != k:
                        bad(f"overlaps: its own plan's {tiles[t][0]} on tile {t}")
                        break
                    tiles[t] = (item, k)
        for kind_, n in count.items():
            if n > 3:
                out.append(finding("plan-sanity", name, f"... {n - 3} more: {kind_}", fix=fix_for(name)))
    return out


def rule_queue_graph(d):
    out = []
    plans, families = d.graph.get("plans", {}), d.graph.get("families", {})
    hold = set(_json(PINS, {}).get("hold", []))
    for name in d.queue:
        if name in d.plans and name not in plans and not any(name.startswith(f) for f in families) and not name.startswith("defense-auto-"):
            out.append(finding("queue-graph", name, "is queued but has no entry in config/plan-graph.json: the scheduler guesses its class and knows no needs",
                               fix="edit config/plan-graph.json   # then: bin/schedule queue"))
    for name, spec in plans.items():
        if name not in d.plans:
            out.append(finding("queue-graph", name, "is in config/plan-graph.json but has no plan file" +
                               (f" (plans/{name}.json {d.bad[name + '.json']})" if name + ".json" in d.bad else ""), fix=fix_for(name)))
        elif name not in d.queue and not spec.get("optional") and name not in hold and d.world is not None:
            tech = [t for t in spec.get("tech", []) if t in d.world.tech and not d.world.tech[t]["done"]]
            replaced = any(name in p.get("replaces", []) for p in d.plans.values())
            if not tech and not replaced:
                out.append(finding("queue-graph", name, "is in config/plan-graph.json, its research is done, and it is not queued",
                                   fix="bin/schedule queue   # says why it is left out", level="I"))
    return out


def rule_needs_order(d):
    out = []
    plans = d.graph.get("plans", {})
    place = {n: i for i, n in enumerate(d.queue)}
    for i, name in enumerate(d.queue):
        spec = plans.get(name) or {}
        if name not in d.plans or d.share(name) >= 1:
            continue
        for q in spec.get("needs", []):
            if q in d.plans and d.share(q) >= 0.9:
                continue
            if q in place and place[q] < i:
                continue
            where = f"is queued after it (#{place[q] + 1} > #{i + 1})" if q in place else "neither stands nor is queued"
            out.append(finding("needs-order", name, f"needs {q}, which {where}: the plan is built with nothing to feed it",
                               fix="bin/schedule queue --write   # or config/queue-pins.json (first/after/hold)"))
        if d.world is not None:
            for t in spec.get("tech", []):
                if t in d.world.tech and not d.world.tech[t]["done"]:
                    out.append(finding("needs-order", name, f"is queued but its research {t} is missing: the foreman stops at it",
                                       fix="bin/schedule queue --write", level="W"))
    return out


def builder_leaves(d, bill):
    """What the builders must find in the depots for a bill: {item: count} after hand-crafting
    everything they can (the way agent/schedule.py `pay` does, with the depot stock taken first)."""
    stock, short = Counter(d.depot), Counter()

    def pay(item, n, depth=0):
        got = min(n, stock[item])
        stock[item] -= got
        n -= got
        if n <= 0:
            return
        r = d.world.handmade(item) if d.world is not None else None
        if not r or not r["enabled"] or depth > 12:
            short[item] += n
            return
        runs = math.ceil(n / r["makes"][item])
        for ing, amount in r["ing"]:
            pay(ing, amount * runs, depth + 1)

    for item, n in bill.items():
        pay(item, n)
    return short


def delivered_to(m, n):
    """Items the model's inserters and drills bring to entity n (a chest)."""
    from .oil import footprint
    got = set()
    src_of = {k: src for k, src, _ in m.inserters}
    for t in footprint(m.ents[n]):
        for k in m.drops.get(t, []):
            src = src_of[k]
            key = src if src in m.belts else m.at.get(src)
            if key is not None:
                got |= m.items[key]
    return got


def rule_gate(d):
    """Queue deadlocks: the builders wait for an item that never comes."""
    out = []
    if d.world is None:
        return out
    m = d.model
    chests = defaultdict(list)
    for dep in d.depots:
        if dep.get("item") and not dep.get("returns"):
            chests[dep["item"]].append(dep["chest"])
    arrives = {}

    def supplied(item):
        if item not in arrives:
            arrives[item] = False
            for cx, cy in chests.get(item, []):
                n = m.at.get((math.floor(cx), math.floor(cy)))
                if n is not None and item in delivered_to(m, n):
                    arrives[item] = True
        return arrives[item]

    seen = set()
    for name in d.queue:
        if name not in d.plans or name not in d.scope:
            continue
        bill = Counter()
        for e in d.plans[name]["entities"]:
            if not d.stands(e):
                bill[e["item"]] += 1
                for item, n in (e.get("put") or {}).items():
                    bill[item] += n
        for item, n in sorted(builder_leaves(d, bill).items()):
            if item in NATURAL or supplied(item) or (name, item) in seen:
                continue
            seen.add((name, item))
            if item not in chests:
                why = "no depot chest is set for it in config/depots.json"
            else:
                c = chests[item][0]
                why = f"no inserter of a standing or queued plan brings it to its depot chest at ({c[0]:g},{c[1]:g})"
            r = d.world.recipes.get(item)
            hand = ("its recipe is not researched" if r and not r["enabled"] else "builders cannot hand-craft it"
                    if r else "it has no recipe")
            c = chests.get(item, [[None, None]])[0]
            out.append(finding("gate", name, f"needs {n:g} more {item} than the depots hold ({d.depot[item]}); {hand} and {why}",
                               c[0], c[1], fix=f"bin/integrate at {math.floor(c[0])} {math.floor(c[1])}   # what reaches the depot; then queue the plan that makes {item}"
                               if c[0] is not None else f"add a depot for {item} (config/depots.json) fed by the plan that makes it"))
    return out


# --- rules on ground ---------------------------------------------------------------------------

def _same_spot(a, b):
    """Two plans mean one entity: same thing on the same centre (belts: laid the same way)."""
    if (a["x"], a["y"]) != (b["x"], b["y"]):
        return False
    if a["item"] == b["item"]:
        return a["item"] not in BELTS or (a.get("dir", "north"), a.get("ug")) == (b.get("dir", "north"), b.get("ug"))
    return a["item"] in TIER and TIER.get(b["item"]) == TIER[a["item"]]


def rule_overlap(d):
    out, spot, pairs = [], {}, defaultdict(list)
    replaces = {n: set(d.plans[n].get("replaces", [])) for n in d.scope}
    for name in d.scope:
        for e in d.plans[name]["entities"]:
            if d.proto(e["item"]) is None and e["item"] not in d.protos:
                continue
            for t in d.cells(e):
                if t in spot and spot[t][0] != name:
                    other, o = spot[t]
                    if not (_same_spot(o, e) or e.get("replace") or o.get("replace")
                            or other in replaces[name] or name in replaces.get(other, ())):
                        pairs[(other, name)].append((t, o, e))
                else:
                    spot[t] = (name, e)
    for (a, b), hits in sorted(pairs.items()):
        t, o, e = hits[0]
        turned = o["item"] == e["item"] and (o["x"], o["y"]) == (e["x"], e["y"])
        what = (f"{e['item']} faces {o.get('dir', 'north')} in {a} and {e.get('dir', 'north')} in {b}" if turned
                else f"{o['item']} of {a} and {e['item']} of {b}")
        out.append(finding("overlap", b, f"{len(hits)} tiles shared with {a}: {what} on tile {t}", e["x"], e["y"],
                           fix=f"{fix_for(b)}   # then: bin/oil check {b}"))
    return out


def rule_occupied(d):
    out = []
    for name in d.scope:
        hits = []
        for e in d.plans[name]["entities"]:
            if d.stands(e) or e.get("replace") or e["item"] not in d.protos:
                continue
            cells = d.cells(e)
            wet = [t for t in cells if t in d.water]
            if wet and e["item"] != "offshore-pump":
                hits.append((e, f"is on water (tile {wet[0]})", fix_for(name)))
                continue
            for t in cells:
                r = d.tiles.get(t)
                if not r or "entity-ghost" in (r[0], r[1]):
                    continue        # builders revive a ghost of the same entity and cancel any other (crew.lua place)
                rock = r[1] == "simple-entity" and r[8] != "player"
                centre = (half(r[2]), half(r[3]))
                if rock or (centre == (half(e["x"]), half(e["y"])) and r[0] in TIER and TIER.get(e["item"]) == TIER[r[0]]):
                    continue        # builders mine rocks; another tier is upgraded in place
                if r[8] == "player" and r[0] in BELTS and e["item"] in BELTS:
                    continue        # a belt piece of ours where another belt piece belongs is swapped (build.py)
                where = f"({r[2]:g},{r[3]:g})"
                if r[8] != "player":
                    fix = "bin/tidy run --dry   # then: bin/tidy run --wrecks" if r[1] != "cliff" else fix_for(name)
                    hits.append((e, f"cannot be placed: a {r[0]} ({r[8]}) is at {where}", fix))
                elif any(n in d.scope and n != name for n in d.owners(r[2], r[3], r[0])):
                    break           # another queued plan's entity: rule overlap says it
                elif d.owners(r[2], r[3], r[0]):
                    own = sorted(set(d.owners(r[2], r[3], r[0])))
                    hits.append((e, f"cannot be placed: {r[0]} of {'+'.join(own)} ({'its own plan' if own == [name] else 'not queued'}) stands at {where}", fix_for(name)))
                else:
                    hits.append((e, f"cannot be placed: a {r[0]} that no plan owns stands at {where} (placed by hand?)",
                                 f"bin/tidy survey   # an orphan; to remove it: bin/build scrap {math.floor(r[4])} {math.floor(r[5])} {math.ceil(r[6])} {math.ceil(r[7])}"))
                break
        for e, text, fix in hits[:4]:
            out.append(finding("occupied", name, f"{e['item']} at ({e['x']:g},{e['y']:g}) {text}", e["x"], e["y"], fix))
        if len(hits) > 4:
            out.append(finding("occupied", name, f"... {len(hits) - 4} more entities of this plan stand on something", fix=f"bin/build check plans/{name}.json --partial"))
    return out


def rule_nest(d):
    """Builders walk to every unbuilt entity. Inside a nest's circle (two chunks round a nest the
    pollution reaches, 40 tiles round a quiet one) the nest's guards kill them, the foreman sends
    the next, and the plan never stands (2026-12-20: 30 workers in half an hour by (-413,-198)).
    A generator routes round nests (agent/military.py safe_route); a nest that moved next to a
    plan is bin/assault's. What stands already is not reported: nobody walks there for it."""
    from . import safepath
    out = []
    if not d.nests:
        return out
    for name in d.scope:
        hits = [e for e in d.plans[name]["entities"]
                if isinstance(e.get("x"), (int, float)) and not d.stands(e) and safepath.near((e["x"], e["y"]), d.nests)]
        if not hits:
            continue
        n = safepath.near((hits[0]["x"], hits[0]["y"]), d.nests)
        out.append(finding("nest", name, f"{len(hits)} unbuilt entities within {n[2]:.0f} tiles of the nest at "
                                         f"({n[0]:.0f},{n[1]:.0f}), first {hits[0]['item']} at ({hits[0]['x']:g},{hits[0]['y']:g})",
                           hits[0]["x"], hits[0]["y"],
                           "route the generator round the nest (agent/safepath.py, military.safe_route) and regenerate, "
                           "or clear the nest: bin/assault"))
    return out


# --- rules on power ----------------------------------------------------------------------------

class _Union:
    def __init__(self, n):
        self.p = list(range(n))

    def find(self, a):
        while self.p[a] != a:
            self.p[a] = self.p[self.p[a]]
            a = self.p[a]
        return a

    def join(self, a, b):
        self.p[self.find(a)] = self.find(b)


def pole_net(d):
    """Poles that stand and poles of the scope, wired wherever two are within reach of both.
    Returns (nodes, edges, lit): nodes [(x, y, wire, supply, plan or None)], lit = indexes of the
    standing poles in a network with a generator (the largest network when none is known)."""
    nodes, seen = [], set()
    for r in d.standing:
        if r[1] == "electric-pole" and r[8] == "player":
            p = d.proto(r[0]) or {}
            nodes.append((r[2], r[3], p.get("wire", 7.5), p.get("supply", 2.5), None))
            seen.add((half(r[2]), half(r[3])))
    n_standing = len(nodes)
    for name in d.scope:
        for e in d.plans[name]["entities"]:
            p = d.proto(e["item"])
            if p and p["type"] == "electric-pole" and (half(e["x"]), half(e["y"])) not in seen:
                seen.add((half(e["x"]), half(e["y"])))
                nodes.append((e["x"], e["y"], p["wire"], p["supply"], name))
    grid = defaultdict(list)
    for i, nd in enumerate(nodes):
        grid[(int(nd[0] // 32), int(nd[1] // 32))].append(i)
    edges = []
    for i, a in enumerate(nodes):
        cx, cy = int(a[0] // 32), int(a[1] // 32)
        for gx in (cx - 1, cx, cx + 1):
            for gy in (cy - 1, cy, cy + 1):
                for j in grid[(gx, gy)]:
                    if j > i and math.dist(a[:2], nodes[j][:2]) <= min(a[2], nodes[j][2]):
                        edges.append((i, j))
    u = _Union(len(nodes))
    for i, j in edges:
        if i < n_standing and j < n_standing:
            u.join(i, j)
    gens = [r for r in d.standing if r[1] in ("generator", "solar-panel") and r[8] == "player"]
    fed = set()
    for i in range(n_standing):
        x, y, _, s, _ = nodes[i]
        if any(g[4] < x + s and g[6] > x - s and g[5] < y + s and g[7] > y - s for g in gens):
            fed.add(u.find(i))
    if not fed and n_standing:
        size = Counter(u.find(i) for i in range(n_standing))
        fed = {size.most_common(1)[0][0]}
    lit = {i for i in range(n_standing) if u.find(i) in fed}
    return nodes, edges, lit, n_standing, u


def rule_poles(d):
    """pole-island, power-order and standing-island in one pass over the queue order."""
    out = []
    nodes, edges, lit, n_standing, u0 = pole_net(d)
    if not nodes:
        return out
    dark = defaultdict(list)
    for i in range(n_standing):
        if i not in lit:
            dark[u0.find(i)].append(i)
    for group in sorted(dark.values(), key=len, reverse=True)[:12]:
        x, y = nodes[group[0]][:2]
        owners = sorted({p for i in group for p, _ in d.owned.get((half(nodes[i][0]), half(nodes[i][1])), [])})
        out.append(finding("standing-island", "+".join(owners[:3]) or "(standing)",
                           f"{len(group)} standing poles around ({x:g},{y:g}) are within wire reach of no pole of the network that has the generators",
                           x, y, fix="bin/integrate power   # then a pole line: " + (fix_for(owners[0]) if owners else "bin/power status")))
    order = {n: k for k, n in enumerate(d.scope)}
    adj = defaultdict(list)
    for i, j in edges:
        adj[i].append(j)
        adj[j].append(i)
    reach, first_lit = set(lit), {}
    # Plans in queue order: a pole is lit once a chain of standing and already built poles reaches it.
    for k, name in enumerate(d.scope):
        mine = [i for i in range(n_standing, len(nodes)) if nodes[i][4] == name]
        todo = [i for i in mine if any(j in reach for j in adj[i])]
        while todo:
            i = todo.pop()
            if i in reach or (i >= n_standing and order[nodes[i][4]] > k):
                continue
            reach.add(i)
            first_lit.setdefault(i, k)
            todo += [j for j in adj[i] if j not in reach]
    by_plan = defaultdict(lambda: ([], []))
    for i in range(n_standing, len(nodes)):
        name = nodes[i][4]
        if i not in reach:
            by_plan[name][0].append(i)
        elif first_lit[i] > order[name]:
            by_plan[name][1].append(i)
    for name, (island, late) in sorted(by_plan.items(), key=lambda kv: order[kv[0]]):
        if island:
            x, y = nodes[island[0]][:2]
            out.append(finding("pole-island", name, f"{len(island)} poles reach the powered network through no standing or queued pole (first at ({x:g},{y:g}))",
                               x, y, fix=f"{fix_for(name)}   # then: bin/integrate power"))
        if late:
            x, y = nodes[late[0]][:2]
            via = d.scope[max(first_lit[i] for i in late)]
            out.append(finding("power-order", name, f"{len(late)} poles have power only once {via} (queued later) stands (first at ({x:g},{y:g}))",
                               x, y, fix="bin/schedule queue   # or add the need to config/plan-graph.json"))
    return out


def rule_unpowered(d):
    out = []
    grid = defaultdict(list)
    for x, y, _, s, _ in pole_net(d)[0]:
        grid[(int(x // 16), int(y // 16))].append((x, y, s))
    for name in d.scope:
        hits = []
        for e in d.plans[name]["entities"]:
            p = d.proto(e["item"])
            if not p or not p.get("electric") or p["type"] == "electric-pole":
                continue
            w, h = d.size(e)
            x1, y1, x2, y2 = e["x"] - w / 2, e["y"] - h / 2, e["x"] + w / 2, e["y"] + h / 2
            cx, cy = int(e["x"] // 16), int(e["y"] // 16)
            if not any(x1 < px + s and x2 > px - s and y1 < py + s and y2 > py - s
                       for gx in (cx - 1, cx, cx + 1) for gy in (cy - 1, cy, cy + 1) for px, py, s in grid[(gx, gy)]):
                hits.append(e)
        if hits:
            e = hits[0]
            kinds = Counter(h["item"] for h in hits)
            out.append(finding("unpowered", name, f"{len(hits)} electric entities are in no pole's supply area ("
                               + ", ".join(f"{n} {i}" for i, n in kinds.most_common(3)) + f"; first {e['item']} at ({e['x']:g},{e['y']:g}))",
                               e["x"], e["y"], fix=fix_for(name)))
    return out


# --- rules on the flow model -------------------------------------------------------------------

STANDING = "(standing)"
POS = re.compile(r"\((-?\d+(?:\.\d+)?), (-?\d+(?:\.\d+)?)\)")


def _mine(d, m, n):
    return m.owner[n] in d.scope or bool(m.owners[n] & set(d.scope))


def _doctor(x, y):
    return f"bin/integrate at {math.floor(x)} {math.floor(y)}   # live: bin/doctor row {math.floor(y)}"


def rule_consumer(d):
    """Machines whose ingredient no belt, inserter or chest of any plan (or anything standing)
    delivers: brick furnaces without a stone belt."""
    from .integrate import FUEL, kind
    m, groups = d.model, defaultdict(list)
    for n, e in enumerate(m.ents):
        if e is None:
            continue
        k = kind(e)
        if n in m.wants:
            missing = m.wants[n] - m.got[n]
            if missing:
                for item in sorted(missing):
                    groups[(m.owner[n], "get no " + item)].append((e, e.get("recipe", "rocket-part")))
        elif k == "furnace":
            if not m.items[n]:
                groups[(m.owner[n], "get nothing to smelt")].append((e, e["item"]))
            elif e["item"] in ("stone-furnace", "steel-furnace") and not m.got[n] & FUEL:
                groups[(m.owner[n], "get no fuel")].append((e, e["item"]))
        elif k == "boiler" and not m.got[n] & FUEL:
            groups[(m.owner[n], "get no fuel")].append((e, e["item"]))
        elif k == "lab" and not m.got[n]:
            groups[(m.owner[n], "get no science pack")].append((e, e["item"]))
    out = []
    for (plan, text), hits in sorted(groups.items()):
        ents = [e for e, _ in hits]
        e = min(ents, key=lambda q: (q["x"], q["y"]))
        standing = plan == STANDING
        what = ", ".join(f"{n} {w}" for w, n in Counter(w for _, w in hits).most_common(5))
        out.append(finding("consumer", plan, f"{len(ents)} machines ({what}) {text}: no plan or standing entity delivers it (first at ({e['x']:g},{e['y']:g}))",
                           e["x"], e["y"], fix=_doctor(e["x"], e["y"]) if standing else f"{_doctor(e['x'], e['y'])}; then {fix_for(plan)}",
                           level="I" if standing else None))
    return out


def rule_producer(d):
    """Machines and furnaces nothing takes the product from."""
    from .integrate import kind
    from .oil import footprint
    m, groups = d.model, defaultdict(list)
    for n, e in enumerate(m.ents):
        if e is None:
            continue
        k = kind(e)
        if k == "furnace" or (k == "assembling-machine" and e.get("recipe")):
            r = d.recipes.get(e.get("recipe")) if e.get("recipe") else None
            if e.get("recipe") and (not r or not r["out"]):
                continue            # only fluids come out (or the recipe is unknown)
            if not any(m.grabs.get(t) for t in footprint(e)):
                groups[(m.owner[n], e["item"], e.get("recipe") or "smelting")].append(e)
    out = []
    for (plan, item, recipe), ents in sorted(groups.items()):
        e = min(ents, key=lambda q: (q["x"], q["y"]))
        out.append(finding("producer", plan, f"{len(ents)} x {item} ({recipe}): no inserter takes the product out (first at ({e['x']:g},{e['y']:g}))",
                           e["x"], e["y"], fix=_doctor(e["x"], e["y"]) if plan == STANDING else fix_for(plan),
                           level="I" if plan == STANDING else None))
    return out


FLOW_KINDS = [(re.compile(r"gets no |gets nothing"), None),                       # rule consumer says these with positions
              (re.compile(r"nothing to (pick from|drop to)|has no exit|laid two ways"), "loose-end"),
              (re.compile(r"belt ends at"), "producer"),
              (re.compile(r"nothing is ever put on it|carries? "), "empty-belt")]


def _accepted(rows, section):
    """Drop what config/interfaces.json accepts for a section of bin/integrate."""
    from . import integrate
    accept = integrate.allowed(integrate.ledger(), section)
    return [r for r in rows if not any(frag in f"{r[0]}: {r[1]}" for frag in accept)]


def rule_integrate(d):
    """The sections of `bin/integrate check` over the same model, one finding per row."""
    from . import integrate
    m, led, out = d.model, integrate.ledger(), []

    def add(rule, plan, text, level=None, fix=None):
        pos = POS.search(text)
        x, y = (float(pos[1]), float(pos[2])) if pos else (None, None)
        standing = plan == STANDING
        out.append(finding(rule, plan, text, x, y, level="I" if standing else level,
                           fix=fix or (_doctor(x, y) if x is not None else "bin/integrate check")
                           + ("" if standing or plan in ("?", "-") else f"; then {fix_for(plan)}")))

    rows = list(m.flow_problems()) + [(plan, f"{len(tiles)} belt tiles carry {' | '.join(combo)} (first {min(tiles)})")
                                      for (plan, combo), tiles in sorted(m.mixed().items())]
    for plan, text in _accepted(rows, "flow"):
        rule = next((r for pattern, r in FLOW_KINDS if pattern.search(text)), "loose-end")
        if rule:
            add(rule, plan, text)
    for hid, good, text in integrate.check_links(m, led):
        if not good:
            add("integrate-links", hid.split(">")[-1] if ">" in hid else hid, f"handover {hid}: {text}", fix="bin/integrate links")
    for stage, lane, s, dem, cap, ok, give, take in integrate.check_lanes(led):
        row = f"{stage}: {lane} supply {s:g} (belt {cap}) < demand {dem:g}/min  gives {give} takes {take}"
        if not ok and not any(frag in row for frag in integrate.allowed(led, "lanes")):
            add("integrate-lanes", stage, row, fix="bin/integrate lanes")
    for plan, text in _accepted(m.fluid_problems(), "fluids"):
        add("integrate-fluids", plan, text, fix=f"bin/oil check {plan}" if plan != "?" else "bin/integrate check")
    for plan, text in _accepted([(p, t) for p, k, t in m.hand_fed() if k == "supply"], "chests"):
        add("integrate-chests", plan, text, fix="bin/integrate chests")
    try:
        for plan, text in _accepted(integrate.check_graph(m, d.graph), "graph"):
            if "has a plan file but no entry" not in text and "has no plan file" not in text:   # rule queue-graph
                add("integrate-graph", plan, text, fix="edit config/plan-graph.json   # then: bin/integrate graph")
    except (KeyError, OSError, ValueError) as error:
        out.append(finding("lint", "-", f"bin/integrate graph could not run: {error!r}", fix="bin/integrate graph"))
    return [f for f in out if f["plan"] in d.scope or f["plan"] in (STANDING, "?", "-") or f["rule"].startswith("integrate-")]


def _src_key(m, src):
    return src if src in m.belts else m.at.get(src)


def rule_inserter_throughput(d):
    """Per machine: what its inserters can move against what the recipe takes and makes at full
    speed. An inserter moves 60 x rotation speed x hand size items a second (the cached prototype
    numbers); belt pickup is a few percent slower, a chest a little faster."""
    from .oil import footprint
    m, groups = d.model, defaultdict(list)
    src_of = {k: src for k, src, _ in m.inserters}
    for n, e in enumerate(m.ents):
        if e is None or not e.get("recipe") or not _mine(d, m, n):
            continue
        rates = d.rates(e)
        if not rates:
            continue
        ins, outs = rates
        cells = footprint(e)
        feeders = []
        for k in {k for t in cells for k in m.drops.get(t, [])}:
            cap = d.inserter_rate(m.ents[k]["item"])
            key = _src_key(m, src_of[k])
            carry = (m.items[key] if key is not None else set()) & set(ins)
            if cap and carry:
                feeders.append((cap, carry))
        worst = (1.0, "")
        for item, dem in ins.items():
            cap = sum(c for c, carry in feeders if item in carry)
            if cap and cap / dem < worst[0]:
                worst = (cap / dem, f"its inserters bring {cap * 60:.0f}/min of {item}, the recipe takes {dem * 60:.0f}/min")
        served = {i for _, carry in feeders for i in carry}
        if served:
            cap, dem = sum(c for c, _ in feeders), sum(ins[i] for i in served)
            if cap / dem < worst[0]:
                worst = (cap / dem, f"its {len(feeders)} inserters bring {cap * 60:.0f}/min in all, the recipe takes {dem * 60:.0f}/min of {', '.join(sorted(served))}")
        takers = [d.inserter_rate(m.ents[k]["item"]) for k in {k for t in cells for k in m.grabs.get(t, [])}]
        takers = [c for c in takers if c]
        made = sum(outs.values())
        if takers and made and sum(takers) / made < worst[0]:
            worst = (sum(takers) / made, f"its inserters take out {sum(takers) * 60:.0f}/min, the recipe makes {made * 60:.0f}/min")
        if worst[0] < TIGHT:
            groups[(m.owner[n], e["item"], e["recipe"], worst[1], round(worst[0] * 100))].append(e)
    out = []
    for (plan, item, recipe, text, pct), ents in sorted(groups.items(), key=lambda kv: kv[0][4]):
        e = min(ents, key=lambda q: (q["x"], q["y"]))
        out.append(finding("inserter-throughput", plan, f"{len(ents)} x {item} ({recipe}) run at {pct}% at most: {text} (first at ({e['x']:g},{e['y']:g}))",
                           e["x"], e["y"], fix=f"bin/ratio check plans/{plan}.json --offline   # a second or a fast inserter; then {fix_for(plan)}"))
    return out


def belt_runs(m):
    """Belt tiles that are connected, either way: [set of tiles]."""
    seen, runs = set(), []
    for t in m.belts:
        if t in seen:
            continue
        run, todo = set(), [t]
        while todo:
            u = todo.pop()
            if u in run:
                continue
            run.add(u)
            todo += [v for v in m.nxt.get(u, []) if v in m.belts] + m.prev.get(u, [])
        seen |= run
        runs.append(run)
    return runs


def rule_belt_runs(d):
    """row-feed and belt-throughput: per connected belt run, what its sources can bring of each
    item against what the machines on it take at full speed. Upstream machines are served first,
    so a short run starves its last machines."""
    from .integrate import SMELT, kind
    m, out = d.model, []
    src_of = {k: (src, dst) for k, src, dst in m.inserters}
    made_by = {v: k for k, v in SMELT.items()}
    for run in belt_runs(m):
        supply, demand = Counter(), Counter()
        sources, takers, unknown = Counter(), defaultdict(list), set()
        splitter = any(m.ents[m.belts[t]]["item"] in TIERS[2] for t in run)
        for t in run:
            if t in m.inlets:
                unknown.add(m.inlets[t])            # a declared inlet: the rate is the ledger's business
            for n in m.drill_on.get(t, []):
                for item in m.items[t] & {"iron-ore", "copper-ore", "coal", "stone", "uranium-ore"}:
                    supply[item] += d.speeds.get("drill") or 0
                    sources["drills"] += 1
                    break
            for k in m.drops.get(t, []):
                src = src_of[k][0]
                if src in run:
                    continue
                cap, key = d.inserter_rate(m.ents[k]["item"]), _src_key(m, src)
                if not cap or key is None:
                    continue
                e = m.ents[key] if not isinstance(key, tuple) else None
                if e is None:                        # from another belt run: as much as the inserter moves
                    for item in m.items[key]:
                        supply[item] += cap / max(1, len(m.items[key]))
                elif e.get("recipe") and d.rates(e):
                    for item, rate in d.rates(e)[1].items():
                        supply[item] += min(cap, rate)
                elif kind(e) == "furnace":
                    speed = d.speeds["machines"].get(e["item"])
                    for item in m.items[key]:
                        r = d.recipes.get(item)
                        if speed and r and r.get("seconds"):
                            supply[item] += min(cap, speed / r["seconds"] * r["out"].get(item, 1))
                        else:
                            unknown.add(item)
                else:                                # a chest: as much as the inserter moves
                    for item in m.items[key]:
                        supply[item] += cap / max(1, len(m.items[key]))
                sources["inserters"] += 1
            for k in m.grabs.get(t, []):
                dst = src_of[k][1]
                key = _src_key(m, dst)
                cap = d.inserter_rate(m.ents[k]["item"])
                if key is None or isinstance(key, tuple) or not cap:
                    continue
                e = m.ents[key]
                if e.get("recipe") and d.rates(e) and key in m.wants:
                    for item in m.wants[key] & m.items[t]:
                        demand[item] += min(cap, d.rates(e)[0].get(item, 0))
                        takers[item].append((key, e))
                elif kind(e) == "furnace":
                    speed = d.speeds["machines"].get(e["item"])
                    for item in m.items[t] & set(SMELT):
                        r = d.recipes.get(SMELT[item])
                        if speed and r and r.get("seconds"):
                            demand[item] += min(cap, speed / r["seconds"] * r["in"].get(item, 1))
                            takers[item].append((key, e))
        lanes = [d.lane_rate(m.ents[m.belts[t]]["item"]) for t in run]
        lane = min([x for x in lanes if x] or [0])
        for item, dem in sorted(demand.items()):
            owners = Counter(m.owner[key] for key, _ in takers[item])
            plan = next((p for p, _ in owners.most_common() if p in d.scope), None)
            if plan is None:
                continue
            e = min((e for _, e in takers[item]), key=lambda q: (q["x"], q["y"]))
            n = len({key for key, _ in takers[item]})
            sup = supply.get(item, 0)
            if sup and item not in unknown and dem > sup * 1.05:
                src = ", ".join(f"{c} {w}" for w, c in sources.items())
                out.append(finding("row-feed", plan, f"belt run of {len(run)} tiles: {n} machines take up to {dem * 60:.0f}/min of {item}, "
                                   f"its sources ({src}) bring at most {sup * 60:.0f}/min: about {math.ceil(n * (1 - sup / dem))} of {n} starve "
                                   f"(first taker at ({e['x']:g},{e['y']:g}))", e["x"], e["y"],
                                   fix=f"bin/doctor row {math.floor(e['y'])}   # more sources or fewer machines; then {fix_for(plan)}"))
            cap = lane * (2 if len({i for t in run for i in m.items[t]}) <= 1 else 1)
            if lane and not splitter and dem > cap * 1.02:
                out.append(finding("belt-throughput", plan, f"belt run of {len(run)} tiles: {n} machines take up to {dem * 60:.0f}/min of {item}, "
                                   f"{'both lanes' if cap > lane else 'one lane'} of the belt carry {cap * 60:.0f}/min (first taker at ({e['x']:g},{e['y']:g}))",
                                   e["x"], e["y"], fix=f"bin/ratio check plans/{plan}.json --offline   # a faster belt or a second one; then {fix_for(plan)}"))
        for item, sup in sorted(supply.items()):
            if lane and not splitter and sup > lane * 2 * 1.02:
                t = min(run)
                plan = m.owner[m.belts[t]]
                if plan in d.scope:
                    out.append(finding("belt-throughput", plan, f"belt run of {len(run)} tiles from {t}: its sources bring {sup * 60:.0f}/min of {item}, "
                                       f"the belt carries {lane * 2 * 60:.0f}/min: the last sources stand idle", t[0] + 0.5, t[1] + 0.5,
                                       fix=fix_for(plan), level="I"))
    return out


# --- rules from other modules ------------------------------------------------------------------

def inside(rings, x, y, cell=4):
    """How deep inside the factory outline a point is (agent/perimeter.py `depth`): 0 outside."""
    c = (math.floor(x / cell), math.floor(y / cell))
    for ring in rings:
        if c in ring["cells"]:
            return min(math.dist((x, y), (e[0] * cell + cell / 2, e[1] * cell + cell / 2)) for e in ring["edge"])
    return 0.0


def rule_defence_inside(d, rings=None, turret_deep=None):
    """Turrets and radars inside the outline: enemies never spawn there, so a turret that reaches
    no outline point and a radar (whose place inside its range does not matter) only cost room."""
    if rings is None:
        from . import perimeter
        rings = perimeter.outline(perimeter.Site())["rings"]
        turret_deep = perimeter.INSIDE
    turret_deep = 22 if turret_deep is None else turret_deep
    out, seen = [], set()

    def look(plan, item, kind_, x, y, stands):
        if (half(x), half(y)) in seen:
            return None
        seen.add((half(x), half(y)))
        deep = inside(rings, x, y)
        if kind_ == "radar" and deep > RADAR_DEEP:
            return (plan, "radar", x, y, deep, stands)
        if kind_ in ("ammo-turret", "electric-turret", "fluid-turret") and deep > turret_deep:
            return (plan, item, x, y, deep, stands)
        return None

    hits = []
    for name in d.scope:
        for e in d.plans[name]["entities"]:
            k = d.kind(e)
            if k in ("radar", "ammo-turret", "electric-turret", "fluid-turret"):
                hits.append(look(name, e["item"], k, e["x"], e["y"], d.stands(e)))
    for r in d.standing:
        if r[8] == "player" and r[1] in ("radar", "ammo-turret", "electric-turret", "fluid-turret"):
            owners = d.owners(r[2], r[3], r[0])
            hits.append(look(owners[0] if owners else STANDING, r[0], r[1], r[2], r[3], True))
    groups = defaultdict(list)
    for h in filter(None, hits):
        groups[(h[0], h[1])].append(h)
    for (plan, item), hs in sorted(groups.items()):
        hs.sort(key=lambda h: -h[4])
        spots = ", ".join(f"({h[2]:g},{h[3]:g}) {h[4]:.0f} in{'' if h[5] else ' (unbuilt)'}" for h in hs[:6])
        fix = ("bin/perimeter pickup --dry   # then: bin/perimeter pickup" if item != "radar"
               else "docs/guards.md (radars on the ring corners)   # the generator change that moves them")
        out.append(finding("defence-inside", plan, f"{len(hs)} x {item} inside the factory outline: {spots}", hs[0][2], hs[0][3], fix=fix))
    return out


def rule_tidy(d):
    """`bin/tidy walk` over the scope: unreachable entities and traps."""
    from . import tidy
    out = []
    files = {n: p for n, p in d.plans.items()}
    walk = tidy.Walk(plans=[n for n in d.scope], files=files)
    pockets = [p for p in walk.pockets() if p["room"]]
    for name in d.scope:
        stuck = [e for e in d.plans[name]["entities"] if not d.stands(e) and walk.stand_for(e["x"], e["y"]) is None]
        if stuck:
            e = stuck[0]
            out.append(finding("tidy-walk", name, f"{len(stuck)} entities have no standing spot a builder can walk to (first {e['item']} at ({e['x']:g},{e['y']:g}))",
                               e["x"], e["y"], fix=f"bin/tidy walk {name}"))
        for p in pockets:
            if any(owner == name for owner, _ in p["walls"]):
                out.append(finding("tidy-pocket", name, f"helps to enclose a pocket of {p['tiles']} tiles at ({p['x']:g},{p['y']:g}): a builder inside cannot walk out",
                                   p["x"], p["y"], fix=f"bin/tidy walk {name}"))
    return out


def rule_oil(d, names):
    from . import oil
    out = []
    for name in names:
        if name in d.plans:
            for text in oil.check([name], verbose=False):
                pos = POS.search(text)
                out.append(finding("oil-check", name, text, *(float(pos[1]), float(pos[2])) if pos else (None, None),
                                   fix=f"{fix_for(name)}   # then: bin/oil check {name}"))
    return out


# --- the lint ----------------------------------------------------------------------------------

def rule_weak_tier(d):
    """Unbuilt assemblers and furnaces below the best researched tier (the user's rule: no
    resources on weak items no plan needs). A plan written before the research shows here until
    it is generated again. Belts and inserters are by need: belt-throughput, inserter-throughput."""
    from . import layout
    if not d.enabled:
        return []
    out = []
    for name in d.scope:
        ents = [e for e in d.plans[name].get("entities", []) if isinstance(e, dict) and "x" in e and "y" in e]
        fresh = not any(d.stands(e) for e in ents)
        weak, first = Counter(), {}
        for e in ents:
            item = e.get("item")
            if item not in layout.TIER or layout.base(item) not in MACHINE_TIERS or d.stands(e):
                continue
            better = layout.best(item, d.enabled)
            if better != item:
                weak[(item, better)] += 1
                first.setdefault((item, better), e)
        for (item, better), n in sorted(weak.items()):
            e = first[(item, better)]
            hard = fresh
            out.append(finding("weak-tier", name, f"{n} x {item} not built yet while {better} is researched"
                               + (" (a new plan: generate it again)" if hard else ""),
                               e["x"], e["y"], fix_for(name), level="E" if hard else None))
    return out


def rule_lane_capacity(d):
    """smelting.lane_overloads on every queued plan, with the tier that stands where it is higher
    than the plan's (a steel furnace in place of the plan's stone one makes twice as much; a fast
    belt carries twice as much)."""
    from . import layout, smelting
    out = []
    for name in d.scope:
        ents = []
        for e in d.plans[name].get("entities", []):
            if not isinstance(e, dict) or "x" not in e or "y" not in e:
                continue
            r = d.at.get((half(e["x"]), half(e["y"])))
            if r and r[0] != e["item"] and layout.same_family(r[0], e["item"]) and layout.rank(r[0]) > layout.rank(e["item"]):
                e = dict(e, item=r[0])
            ents.append(e)
        for tile, lane, n, per_min, cap in smelting.lane_overloads(ents):
            out.append(finding("lane-capacity", name, f"{n} furnaces put {per_min}/min on the {lane} lane of the belt "
                               f"ending at {tile}, which carries {cap}/min", tile[0] + 0.5, tile[1] + 0.5, fix_for(name)))
    return out


CHECKS = [  # (function, rules it yields, needs the flow model)
    (rule_plan_file, ("plan-file",), False), (rule_git_plans, ("git-plans",), False),
    (rule_plan_sanity, ("plan-sanity",), False), (rule_queue_graph, ("queue-graph",), False),
    (rule_needs_order, ("needs-order",), False), (rule_overlap, ("overlap",), False),
    (rule_occupied, ("occupied",), False), (rule_nest, ("nest",), False), (rule_poles, ("pole-island", "power-order", "standing-island"), False),
    (rule_unpowered, ("unpowered",), False), (rule_gate, ("gate",), True), (rule_consumer, ("consumer",), True),
    (rule_producer, ("producer",), True),
    (rule_integrate, ("loose-end", "empty-belt", "producer", "integrate-links", "integrate-lanes", "integrate-fluids",
                      "integrate-chests", "integrate-graph"), True),
    (rule_inserter_throughput, ("inserter-throughput",), True), (rule_belt_runs, ("row-feed", "belt-throughput"), True),
    (rule_defence_inside, ("defence-inside",), False), (rule_tidy, ("tidy-walk", "tidy-pocket"), False),
    (rule_weak_tier, ("weak-tier",), False), (rule_lane_capacity, ("lane-capacity",), False),
]


def accepted(findings, accept):
    """Split off what config/lint-accept.json accepts: [{"rule", "match" (a fragment of plan + text), "why"}]."""
    keep = []
    for f in findings:
        why = next((a.get("why", "accepted") for a in accept if a.get("rule") in (None, f["rule"])
                    and a.get("match", "") in f"{f['plan']} {f['text']}"), None)
        if why is None:
            keep.append(f)
    return keep


def run(d, only=None, names=None, fold=2):
    """Every check over a Design: the findings, worst first."""
    out = list(d.notes)
    for fn, rules, _ in CHECKS:
        if only and not set(rules) & set(only):
            continue
        try:
            out += fn(d)
        except Exception as error:      # one checker that breaks never hides the others
            out.append(finding("lint", "-", f"{fn.__name__} could not run: {error!r}"[:300], fix="bin/lint --rule " + rules[0]))
    if names and (not only or "oil-check" in only):
        try:
            out += rule_oil(d, names)
        except Exception as error:
            out.append(finding("lint", "-", f"bin/oil check could not run: {error!r}"[:300], fix="bin/oil check " + " ".join(names)))
    if only:
        out = [f for f in out if f["rule"] in only or f["rule"] == "lint"]
    if names:
        out = [f for f in out if f["plan"] in names or any(n in f["text"] for n in names)]
    out = accepted(out, _json(ACCEPT, []))
    out = sorted(out, key=lambda f: (ORDER[f["level"]], list(RULES).index(f["rule"]), f["plan"]))
    return out if fold is None else folded(out, fold)


def folded(findings, keep=2):
    """At most `keep` findings per rule, level and plan; the last one says how many more
    there are (field "n" counts them)."""
    groups = defaultdict(list)
    for f in findings:
        groups[(f["level"], f["rule"], f["plan"])].append(f)
    out = []
    for group in groups.values():
        for f in group[:keep]:
            out.append(dict(f, n=1))
        if len(group) > keep:
            out[-1]["n"] = 1 + len(group) - keep
            out[-1]["text"] += f"  (+{len(group) - keep} more like this: bin/lint {group[0]['plan']} -v --rule {group[0]['rule']})"
    return out


def lint(names=None, everything=False, only=None, fold=2):
    """The design-time lint of the project. Offline: no RCON, nothing is written."""
    with offline():
        d = Design.load(names, everything)
        return run(d, only, names, fold)


def gate(names, d=None):
    """For the scheduler: {plan: [reasons]} for the plans that must not be queued as they are
    (GATE_RULES: file, sanity, overlap, occupied, pole island, unpowered). No flow model, no
    RCON, nothing patched: safe inside the director. A plan is checked against the queue."""
    d = d or Design.load(names)
    names = set(names)
    out = defaultdict(list)
    for fn in (rule_plan_file, rule_plan_sanity, rule_overlap, rule_occupied, rule_nest, rule_poles, rule_unpowered):
        try:
            for f in fn(d):
                if f["level"] == "E" and f["rule"] in GATE_RULES and f["plan"] in names:
                    out[f["plan"]].append(f"{f['rule']}: {f['text']}")
        except Exception:
            continue
    return dict(out)


def line(f):
    where = f"({f['x']:g},{f['y']:g})" if f["x"] is not None else "-"
    return f"{f['level']} {f['rule']:<20} {f['plan']:<22} {where:<16} {f['text']}  => {f['fix']}"


def main():
    args = sys.argv[1:]
    flags = {a for a in args if a.startswith("--")}
    only = None
    names = []
    it = iter(args)
    for a in it:
        if a == "--rule":
            only = set(next(it, "").split(","))
        elif a.startswith("--rule="):
            only = set(a[7:].split(","))
        elif not a.startswith("-"):
            names.append(a.rsplit("/", 1)[-1].removesuffix(".json"))
    if "--help" in flags or "-h" in args:
        print(__doc__)
        return
    if "--rules" in flags:
        for rule, (level, guess, what) in RULES.items():
            print(f"{level} {rule:<20} {'heuristic ' if guess else '          '}{what}")
        return
    found = lint(names or None, "--all" in flags, only, None if "-v" in args else 2)
    if "--errors" in flags:
        found = [f for f in found if f["level"] == "E"]
    count = Counter()
    for f in found:
        count[(f["level"], f["rule"])] += f.get("n", 1)
    errors = sum(n for (level, _), n in count.items() if level == "E")
    if "--json" in flags:
        by_rule = Counter()
        for (level, rule), n in count.items():
            by_rule[rule] += n
        print(json.dumps({"time": int(time.time()), "errors": errors, "count": sum(count.values()),
                          "by_rule": by_rule, "findings": found}, ensure_ascii=False, indent=1))
    else:
        for f in found:
            print(line(f))
        print(f"lint: {sum(count.values())} findings, {errors} errors" + (": " if found else "")
              + ", ".join(f"{rule} {n}{'' if level == 'E' else level.lower()}" for (level, rule), n in sorted(count.items(), key=lambda kv: (ORDER[kv[0][0]], -kv[1]))))
    sys.exit(1 if errors else 0)


# --- run time ----------------------------------------------------------------------------------

REPEAT_N, REPEAT_S = 5, 600        # the same worker error this often in this time
IDLE_S = 300                       # nobody building
GATE_S = 900                       # a gate that does not move
DRY_S = 300                        # a turret without ammunition
ZERO_S = 180                       # a builder item at zero
POWER_SHARE = 0.9
STALE_S = 180                      # world.db is synced every 15 s
RESEARCH_SOON = 300
LINT_EVERY = 900
SOURCE = "guards"

STOPPED = re.compile(r"^(\S+) (?:has nothing to do \(stopped: |stopped \()(.+?)\)")
PART_ERROR = re.compile(r"^error in ([\w ]+): (.{0,80})")
CANNOT = re.compile(r"cannot place (\S+) at (-?[\d.]+),(-?[\d.]+) \((.*?)\)")
PLACING = re.compile(r"^build (\S+): (\d+) builders placing")


def entry(key, text, command, level="warn", x=None, y=None):
    return {"source": SOURCE, "id": key, "level": level, "text": text, "command": command, "x": x, "y": y}


def read_log(path=None, now=None, window=1800, limit=200000):
    """[(seconds ago, text)] of the director's log lines inside the window (the tail only)."""
    path = path or LOG
    now = time.time() if now is None else now
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - limit))
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []
    clock = time.localtime(now)
    today = clock.tm_hour * 3600 + clock.tm_min * 60 + clock.tm_sec
    out = []
    for text in lines:
        m = re.match(r"(\d\d):(\d\d):(\d\d) (.*)", text)
        if m:
            age = (today - (int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]))) % 86400
            if age <= window:
                out.append((age, m[4]))
    return out


def snapshot(state=None, status=None, now=None):
    """What the run-time rules read: one read of world.db and the plan files (about 0.1 s), the
    tail of the log. No RCON."""
    from . import schedule
    now = time.time() if now is None else now
    snap = {"now": now, "status": status, "log": read_log(now=now), "db_age": None, "todo": [], "need": Counter(),
            "depot": Counter(), "depot_items": set(), "dry": [], "power": None, "research": None,
            "queue": list((state or {}).get("research_queue") or _json(AUTO, {}).get("research_queue") or []),
            "eta": None, "workers": len(status or {})}
    try:
        world, graph, plans = schedule.load()
    except Exception as error:
        snap["db_error"] = repr(error)[:120]
        return snap
    try:
        snap["db_age"] = now - world.synced
        row = world.db.execute("select value from meta where key = 'research'").fetchone()
        snap["research"] = row[0] if row and row[0] not in ("", "-", "none", "nil", None) else None
        pts = world.db.execute("select time, value from sample where key = 'research:progress' and time > ? order by time",
                               (world.latest - 300,)).fetchall()
        if len(pts) >= 2 and pts[-1][1] > pts[0][1] and pts[-1][0] > pts[0][0]:
            snap["eta"] = (1 - pts[-1][1]) / ((pts[-1][1] - pts[0][1]) / (pts[-1][0] - pts[0][0]))
        snap["techs_left"] = sum(1 for t in world.tech.values() if not t["done"])
        used, cap = world.rate("power:used_kw", 60), world.rate("power:capacity_kw", 60)
        snap["power"] = (used, cap) if cap else None
        snap["dry"] = sorted((k[0] / 2, k[1] / 2) for k in world.turrets if not world.turret_ammo.get(k))
        snap["depot"] = Counter(world.depot)
        snap["depot_items"] = {dep["item"] for dep in _json(DEPOTS, []) if dep.get("item") and not dep.get("returns")}
        queue = [n for n in _json(QUEUE, []) if n in plans]
        for n in queue:
            p = plans[n]
            if not p.missing:
                continue
            buildable = not p.locked and not p.unmade and all(world.tech.get(t, {"done": True})["done"] for t in p.tech)
            gate_ = None
            if buildable and len(snap["todo"]) < 12:
                rich = Counter(world.depot)
                rich.update({"iron-plate": 10 ** 6, "copper-plate": 10 ** 6})
                _, stop = schedule.afford(world, rich, p.missing)
                if stop:
                    gate_ = (stop[0], world.depot[stop[0]], math.ceil(p.raw.get(stop[0]) or p.bill.get(stop[0]) or stop[1]))
            snap["todo"].append({"plan": n, "left": len(p.missing), "buildable": buildable, "gate": gate_})
            for item, c in p.bill.items():
                snap["need"][item] += c
            for item, c in p.raw.items():
                snap["need"][item] += c
    finally:
        world.db.close()
    return snap


def rt_repeat(snap, mem):
    """The same worker error (or the same failing part of the director) again and again."""
    out = []
    seen = defaultdict(list)
    for age, text in snap["log"]:
        if age > REPEAT_S:
            continue
        m = STOPPED.match(text)
        if m:
            seen[("worker", m[1], m[2])].append(age)
            continue
        m = PART_ERROR.match(text)
        if m:
            seen[("part", m[1], m[2][:40])].append(age)
            continue
        m = CANNOT.search(text)
        if m:
            seen[("place", f"{m[1]} at {m[2]},{m[3]}", m[4])].append(age)
    for (what, who, err), ages in sorted(seen.items()):
        if len(ages) < (REPEAT_N if what != "place" else 3):
            continue
        span = f"{len(ages)} times in {math.ceil((max(ages) - min(ages)) / 60) or 1} min"
        if what == "worker":
            w = (snap.get("status") or {}).get(who) or {}
            x, y = w.get("x"), w.get("y")
            at = f" at ({x:.0f},{y:.0f})" if x is not None else ""
            look = f"bin/look {x:.0f} {y:.0f} 1 20; " if x is not None else ""
            out.append(entry(f"repeat:{who}", f"{who} stopped with \"{err}\" {span}{at}: restarting the job does not help",
                             f"{look}bin/tidy stuck   # what blocks; then bin/tidy run --dry, or bin/crew dismiss {who}", x=x, y=y))
        elif what == "part":
            out.append(entry(f"repeat:part:{who}", f"the director's part \"{who}\" failed {span}: {err}",
                             "tail -50 runtime/logs/director.log   # fix the code, bin/test, then restart the director"))
        else:
            m = re.match(r"(\S+) at (-?[\d.]+),(-?[\d.]+)", who)
            x, y = float(m[2]), float(m[3])
            out.append(entry(f"repeat:place:{m[2]},{m[3]}", f"{m[1]} cannot be placed at ({x:g},{y:g}) ({err}) {span}",
                             f"bin/integrate at {math.floor(x)} {math.floor(y)}   # whose spot; bin/lint --rule occupied,overlap", x=x, y=y))
    return out


def rt_idle(snap, mem):
    """Nobody has been sent to build for IDLE_S while unbuilt, buildable plans are queued."""
    todo = [t for t in snap["todo"] if t["buildable"]]
    ages = [age for age, text in snap["log"] if PLACING.match(text)]
    if not todo or not snap["log"]:
        mem.pop("idle", None)
        return []
    if ages and min(ages) < IDLE_S:
        mem.pop("idle", None)
        return []
    since = mem.setdefault("idle", snap["now"] - (min(ages) if ages else 0))
    if snap["now"] - since < IDLE_S and not ages:
        return []
    gated = [t for t in todo if t["gate"]]
    first = todo[0]
    why = (f"{len(gated)} of them wait for materials (first: {gated[0]['plan']} for {gated[0]['gate'][0]} "
           f"{gated[0]['gate'][1]}/{gated[0]['gate'][2]})" if gated else "none of them waits for materials")
    mins = (min(ages) if ages else snap["now"] - since) / 60
    return [entry("idle", f"no builder was sent out for {mins:.0f} min while {len(todo)} buildable plans are unbuilt "
                  f"(head: {first['plan']}, {first['left']} left); {why}",
                  "bin/schedule bottleneck   # then: tail -30 runtime/logs/director.log")]


def rt_research(snap, mem):
    if snap["db_age"] is None:
        return []
    if not snap.get("techs_left", 1):
        mem.pop("research", None)
        return []
    waiting = [q for q in snap["queue"] if q != snap["research"]]
    if snap["research"] is None:
        since = mem.setdefault("research", snap["now"])
        if snap["now"] - since >= 60:
            return [entry("research", f"nothing is being researched for {(snap['now'] - since) / 60:.0f} min and the queue is empty",
                          "bin/techplan queue   # then: bin/techplan status")]
        return []
    mem.pop("research", None)
    if not waiting and snap["eta"] is not None and snap["eta"] < RESEARCH_SOON:
        return [entry("research-dry", f"{snap['research']} finishes in {snap['eta'] / 60:.0f} min and nothing is queued behind it",
                      "bin/techplan queue", level="info")]
    return []


def rt_gate(snap, mem):
    """A gate (the first item a plan cannot pay) whose depot count has not grown for GATE_S."""
    out, gates = [], mem.setdefault("gates", {})
    live = set()
    for t in snap["todo"]:
        if not t["gate"]:
            continue
        item, have, need = t["gate"]
        key = f"{t['plan']}:{item}"
        live.add(key)
        old = gates.get(key)
        if old is None or have > old[0]:
            gates[key] = (have, snap["now"])
            continue
        if snap["now"] - old[1] >= GATE_S:
            out.append(entry(f"gate:{key}", f"{t['plan']} waits for {item} {have}/{need}; the depots have not gained any for "
                             f"{(snap['now'] - old[1]) / 60:.0f} min", f"bin/lint --rule gate,consumer,row-feed   # who makes {item}; bin/schedule bottleneck"))
    for key in set(gates) - live:
        del gates[key]
    return out


def rt_depot(snap, mem):
    """A builder item with a depot chest that is at zero while queued plans need it."""
    out, zero = [], mem.setdefault("zero", {})
    for item in sorted(snap["depot_items"]):
        if snap["depot"].get(item, 0) > 0 or not snap["need"].get(item):
            zero.pop(item, None)
            continue
        since = zero.setdefault(item, snap["now"])
        if snap["now"] - since >= ZERO_S:
            out.append(entry(f"depot:{item}", f"the depots hold 0 {item} for {(snap['now'] - since) / 60:.0f} min; the unbuilt queued plans need "
                             f"{snap['need'][item]:.0f}", f"bin/doctor   # what starves the {item} line; bin/schedule bottleneck"))
    return out


def rt_turrets(snap, mem):
    dry, since = mem.setdefault("dry", {}), []
    now_dry = {f"{x:g},{y:g}" for x, y in snap["dry"]}
    for key in now_dry:
        dry.setdefault(key, snap["now"])
    for key in set(dry) - now_dry:
        del dry[key]
    since = sorted(k for k, t in dry.items() if snap["now"] - t >= DRY_S)
    if not since:
        return []
    x, y = (float(v) for v in since[0].split(","))
    return [entry("turrets-dry", f"{len(since)} turrets have had no ammunition for 5 min: " + ", ".join(f"({k})" for k in since[:6]),
                  "bin/quartermaster status   # then: bin/quartermaster job", x=x, y=y)]


def rt_power(snap, mem):
    if not snap["power"]:
        return []
    used, cap = snap["power"]
    if used <= cap * POWER_SHARE:
        return []
    return [entry("power", f"power use {used / 1000:.1f} MW is {used / cap:.0%} of the {cap / 1000:.1f} MW capacity: the next machines brown the base out",
                  "bin/power status   # then queue the next power stage (config/queue-pins.json first)")]


def rt_stale(snap, mem):
    if snap.get("db_error"):
        return [entry("world-db", f"runtime/world.db cannot be read ({snap['db_error']}): status, scheduler and guards are blind",
                      "bin/world sync   # then: tail -30 runtime/logs/director.log", level="error")]
    if snap["db_age"] is not None and snap["db_age"] > STALE_S:
        return [entry("world-db", f"runtime/world.db was last synced {snap['db_age'] / 60:.0f} min ago (every 15 s is normal): "
                      "status, scheduler and guards read old numbers", "grep 'error in database' runtime/logs/director.log | tail -3; bin/world sync")]
    return []


RUNTIME_RULES = [rt_stale, rt_repeat, rt_idle, rt_research, rt_gate, rt_depot, rt_turrets, rt_power]


def lint_watch(mem, now, every=LINT_EVERY):
    """`bin/lint --json` as a child every `every` seconds (never in the director's own process);
    the last result becomes one attention item."""
    child = mem.get("lint_child")
    if child is not None and child.poll() is not None:
        mem["lint_child"] = None
        try:
            mem["lint"] = json.loads(LINT_OUT.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            mem["lint"] = None
    elif child is None and now >= mem.get("lint_next", 0):
        mem["lint_next"] = now + every
        LINT_OUT.parent.mkdir(parents=True, exist_ok=True)
        with open(LINT_OUT, "w", encoding="utf-8") as out:
            mem["lint_child"] = subprocess.Popen([sys.executable, str(ROOT / "bin" / "lint"), "--json", "--errors"], cwd=ROOT,
                                                 stdout=out, stderr=subprocess.DEVNULL, start_new_session=True)
    res = mem.get("lint")
    if res and res.get("errors"):
        top = ", ".join(f"{r} {n}" for r, n in sorted(res["by_rule"].items(), key=lambda kv: -kv[1])[:4])
        first = res["findings"][0]
        return [entry("lint", f"bin/lint: {res['errors']} errors in the queued plans ({top}); first: {first['plan']}: {first['text'][:110]}",
                      "bin/lint --errors", level="info")]
    return []


def runtime(state, status=None, now=None, snap=None, every=30, lint_every=LINT_EVERY, write=True):
    """One part of the director's pass: `part("guards", guards.runtime, building, status)`.
    Every `every` seconds: read the snapshot, run the rules, put what they find into
    runtime/attention.json (source "guards") and take away what is over. Returns the entries.
    `state` is the director's state dict (the timers live under state["guards"]); `status` is
    the crew status of this pass (worker positions), or None."""
    now = time.time() if now is None else now
    mem = state.setdefault("guards", {})
    if snap is None and now < mem.get("next", 0):
        return mem.get("last", [])
    mem["next"] = now + every
    snap = snap if snap is not None else snapshot(state, status, now)
    found = []
    for rule in RUNTIME_RULES:
        try:
            found += rule(snap, mem)
        except Exception as error:      # a rule that breaks never hides the others
            found.append(entry(f"broken:{rule.__name__}", f"guard {rule.__name__} failed: {error!r}"[:200], "bin/test tests.test_guards", level="info"))
    if lint_every:
        try:
            found += lint_watch(mem, now, lint_every)
        except Exception as error:
            found.append(entry("broken:lint", f"bin/lint could not be started: {error!r}"[:200], "bin/lint", level="info"))
    if write:
        from . import attention
        ids = {f["id"] for f in found}
        for item in attention.items():
            if item["source"] == SOURCE and item["id"] not in ids:
                attention.clear(SOURCE, item["id"])
        for f in found:
            attention.note(SOURCE, f["id"], f["text"], f["command"], level=f["level"])
    mem["last"] = found
    return found


if __name__ == "__main__":
    main()
