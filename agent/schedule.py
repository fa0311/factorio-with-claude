"""Decide what the foreman builds next: the build order, a forecast of the depots, a budget.

  bin/schedule                    the situation: income, the bottleneck, every plan with its tier
  bin/schedule queue [--write]    the proposed config/build-queue.json, one reason per plan
                                  (--write replaces the file; without it nothing is written)
  bin/schedule sim [--current] [--strict] [--minutes=N] [ITEM=N ...]
                                  the depots over the next hour under the foreman's rules: when
                                  each plan is paid. --current simulates the queue as it is,
                                  --strict a foreman that never passes a plan it cannot pay,
                                  ITEM=N adds items to the depots first (what if)
  bin/schedule budget [--dry]     who may draw what from the depots now -> runtime/budget.json
  bin/schedule bottleneck         the one thing that holds the run back, with numbers

Everything is read from files and runtime/world.db (the director refreshes it every 15 s):
no RCON, nothing is changed in the game. docs/schedule.md explains the rules.

The order, top down (the foreman builds the first unfinished plan it can pay for):
  1 keep    plans that stand (nine tenths or more), so that what biters destroy is rebuilt:
            defence, power, supply, science. A damaged mine or plant is the cheapest income.
  2 defend  defence plans whose protected ground saw ten or more enemies in the last hour
  3 income  mines and smelters of a resource that is short, by payback time (cost / gain)
  4 path    the science chain to the rocket in the order of the stage docs
  5 rest    everything else that can be built now
Plans whose research is missing are left out (the foreman stops at a plan it cannot place);
a plan goes after the plans it needs; power stages go in before the plan that would overload
the plant; a plan the builders keep failing on goes last.

Parallel building (docs/schedule.md "重み"): `assess` is the core. Its gate holds a plan whose
burners or furnaces have no fuel or ore source that stands or is wanted, or whose machines
stand outside turret coverage with no defence plan for them; it pulls the defence plans of
exposed plans in with them. Every plan that passes the gate is buildable at once; `weights`
rank them only for splitting scarce materials, and `allocate` splits the depots in proportion
to weight (bin/schedule weights). The ordered queue is still written for the present foreman.
"""
import json
import math
import re
import sqlite3
import sys
import time
from collections import Counter

from .paths import ROOT, RUNTIME

GRAPH = ROOT / "config" / "plan-graph.json"
QUEUE = ROOT / "config" / "build-queue.json"
DEPOTS = ROOT / "config" / "depots.json"
PLANS = ROOT / "plans"
DB = RUNTIME / "world.db"
BUDGET = RUNTIME / "budget.json"
LOG = RUNTIME / "logs" / "director.log"

PERIMETER = RUNTIME / "perimeter.json"
HELD = RUNTIME / "schedule-held.json"
ALLOCATION = RUNTIME / "allocation.json"

BUILT = 0.9          # share: a plan stands from this share on (the same line as bin/build repair)
ROUND = 150          # physics: entities one team of builders places in a minute (director.log: 454 in 2.7 min)
TEAMS = 4            # physics: plans the director builds at once (CLAUDE.md, director.py)
WORTH = 10           # physics: the foreman waits until a round places this many (director.foreman)
RAMP = 2             # physics: minutes from the last entity to the first plates
STARVED = 5          # physics: minutes the foreman waits at a plan it cannot pay (director.STARVED)
HOUR = 60            # physics: minutes the scheduler looks ahead (the simulation's horizon)
SOON = 0.05          # share: a plan whose research is within this share of the research left to the goal orders its steel and bricks
RANGE = 18           # physics: gun-turret range
COVER = RANGE + 6    # physics: a machine is defended by a turret this close (range plus a biter group's spread)
NEAR = COVER         # physics: enemies this close to a protected plan count as on its ground
ALARM = 0.05         # share: a defence plan whose ground saw this share of the hour's sightings is defended now
ATTACKED = HOUR / 3  # physics: minutes after a loss that a plan counts as under attack
ASSAULT_SHARE = 0.6  # share: of a minute's iron income that one assault may take from the depots
REPAIR_SHARE = 0.025 # share: a loss of this share of an item's income (or of the plant) is a repair that holds assaults back
LOST_TURRETS = 0.1   # share: a defence missing this share of its turrets is a repair
HOLD = 0.1           # share: a new plan is held when more of its machines than this have no turret standing or planned
CELL = 4             # physics: the perimeter's grid (agent/perimeter.py CELL)
POLLUTERS = {"electric-mining-drill", "burner-mining-drill", "stone-furnace", "steel-furnace", "electric-furnace",
             "boiler", "assembling-machine-1", "assembling-machine-2", "assembling-machine-3", "oil-refinery",
             "chemical-plant", "pumpjack", "rocket-silo", "centrifuge", "lab"}   # what biters come for (defense.POLLUTERS)
TURRETS = {"gun-turret", "laser-turret", "flamethrower-turret"}
BURNERS = {"stone-furnace", "steel-furnace", "boiler", "burner-mining-drill"}
FURNACES = {"stone-furnace", "steel-furnace", "electric-furnace"}
DRILLS = {"electric-mining-drill", "burner-mining-drill"}
FUELS = {"coal", "wood", "solid-fuel"}
ORES = {"iron-ore", "copper-ore", "stone", "coal"}
# Priority weights of the tiers (share: what a plan of the tier draws of a scarce material
# against an urgent one). Inside a tier a plan gets between half and all of its tier's weight.
TIER = {"urgent": 1.0, "repair": 0.5, "defend": 0.5, "supply": 0.35, "power": 0.3, "income": 0.25,
        "supplies": 0.25, "robots": 0.15, "path": 0.15, "rest": 0.05, "last": 0.01}
BUILDER_SUPPLY = ("x-east-link", "mall-1")  # plans that feed the builders' depots besides those with depot chests (graph budget.builder_supply adds more)
CLASS_RANK = {"defence": 0, "power": 1, "supply": 2, "science": 3, "expansion": 4}
# A higher tier standing where the plan wants the lower one counts as standing (build.STANDING).
HIGHER = {"transport-belt": ("fast-transport-belt", "express-transport-belt"),
          "underground-belt": ("fast-underground-belt", "express-underground-belt"),
          "splitter": ("fast-splitter", "express-splitter"),
          "inserter": ("fast-inserter", "bulk-inserter"), "fast-inserter": ("bulk-inserter",),
          "assembling-machine-1": ("assembling-machine-2", "assembling-machine-3"),
          "assembling-machine-2": ("assembling-machine-3",),
          "stone-furnace": ("steel-furnace",), "pipe": (), "wooden-chest": ("iron-chest", "steel-chest"),
          "iron-chest": ("steel-chest",)}
# Electric load at work, kW (inserters at the 30 % the power forecast uses).
KW = {"electric-mining-drill": 90, "assembling-machine-1": 75, "assembling-machine-2": 150,
      "assembling-machine-3": 375, "inserter": 4, "long-handed-inserter": 6, "fast-inserter": 14,
      "lab": 60, "chemical-plant": 210, "oil-refinery": 420, "pumpjack": 90, "electric-furnace": 180,
      "radar": 300, "pump": 30, "rocket-silo": 4000}
LOAD = 0.6           # the share of the design load that is drawn at once (measured: about half)
RAW = {"iron-plate", "copper-plate", "steel-plate", "stone", "stone-brick", "wood", "coal", "plastic-bar",
       "sulfur", "iron-ore", "copper-ore"}
IRON = {"iron-plate": 1, "steel-plate": 5}
PACK_LEVEL = ["automation-science-pack", "logistic-science-pack", "chemical-science-pack",
              "production-science-pack", "utility-science-pack"]


DIR16 = {"north": 0, "east": 4, "south": 8, "west": 12}   # world.db entity.dir (defines.direction)
TURNABLE = {"transport-belt", "fast-transport-belt", "express-transport-belt",
            "splitter", "fast-splitter", "express-splitter"}   # what agent/build.py rotates


SITE_SHARE = 0.1     # a plan standing above this share is a site to repair, not a new one to hold


def key(x, y):
    return round(x * 2), round(y * 2)


class World:
    """The game as runtime/world.db has it."""

    def __init__(self):
        db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=10)
        self.db = db
        self.ent, self.dir = {}, {}
        for n, x, y, d in db.execute("select name, x, y, dir from entity where force = 'player'"):
            self.ent[key(x, y)] = n
            self.dir[key(x, y)] = d
        self.status = {key(x, y): (n, s) for n, x, y, s in db.execute("select name, x, y, status from machine")}
        self.recipes = {}
        for name, cat, seconds, enabled in db.execute("select name, category, seconds, enabled from recipe"):
            self.recipes[name] = {"category": cat, "enabled": bool(enabled), "seconds": seconds, "ing": [], "makes": {}, "fluid": False}
        for rec, item, amount, fluid in db.execute("select recipe, item, amount, fluid from ingredient"):
            if rec in self.recipes:
                self.recipes[rec]["ing"].append((item, amount))
                self.recipes[rec]["fluid"] |= bool(fluid)
        for rec, item, amount, fluid in db.execute("select recipe, item, amount, fluid from product"):
            if rec in self.recipes:
                self.recipes[rec]["makes"][item] = amount
        self.tech = {}
        for name, done, units, seconds, packs, requires, trigger in db.execute(
                "select name, researched, units, seconds, packs, requires, trigger from tech"):
            self.tech[name] = {"done": bool(done), "units": units, "seconds": seconds,
                               "packs": [] if packs == "-" else packs.split(","),
                               "requires": [] if requires == "-" else requires.split(","),
                               "trigger": None if trigger == "-" else trigger}
        meta = dict(db.execute("select key, value from meta"))
        self.tick, self.synced = int(meta.get("tick", 0)), int(meta.get("synced", 0))
        self.latest = db.execute("select max(time) from sample").fetchone()[0] or 0
        chests = {key(*d["chest"]) for d in json.loads(DEPOTS.read_text())}
        self.depot, self.people, self.turret_ammo = Counter(), Counter(), {}
        for x, y, holder, item, count in db.execute("select x, y, holder, item, count from stock"):
            if holder == "character":
                self.people[item] += count
            elif holder == "gun-turret":
                self.turret_ammo[key(x, y)] = self.turret_ammo.get(key(x, y), 0) + count
            elif key(x, y) in chests:
                self.depot[item] += count
        self.turrets = [k for k, n in self.ent.items() if n == "gun-turret"]
        self.turret_xy = [(k[0] / 2, k[1] / 2) for k, n in self.ent.items() if n in TURRETS]
        self.registered = chests
        self.chests = {}
        for x, y, holder, item, count in db.execute("select x, y, holder, item, count from stock where holder like '%chest%'"):
            self.chests.setdefault(key(x, y), Counter())[item] += count

    def ore_under(self, x, y):
        row = self.db.execute("select name from resource where x = ? and y = ?", (math.floor(x), math.floor(y))).fetchone()
        return row[0] if row else None

    def rate(self, name, seconds=300):
        """Average of a sample key over the last `seconds` (per minute for made:/used:)."""
        row = self.db.execute("select avg(value) from sample where key = ? and time > ?",
                              (name, self.latest - seconds)).fetchone()
        return row[0] or 0.0

    def stands(self, ent):
        """A belt or splitter that faces another way than its plan says does not stand: the
        plan must be surveyed so the builder turns it (x-chain-01's corner at (240.5,297.5)
        faced east after its old trunk was cut, 2026-12-20; the plan counted complete, the
        director never looked at it again and 28 drills stood blocked behind it)."""
        k = key(ent["x"], ent["y"])
        name = self.ent.get(k)
        if not (name == ent["item"] or name in HIGHER.get(ent["item"], ())):
            return False
        if ent.get("dir") in DIR16 and name in TURNABLE and self.dir.get(k) is not None:
            return self.dir[k] == DIR16[ent["dir"]]
        return True

    def handmade(self, item):
        r = self.recipes.get(item)
        return r if r and r["category"] == "crafting" and not r["fluid"] and r["makes"].get(item) else None

    def raw(self, bill):
        """A bill of items down to plates, stone, wood and what only machines make."""
        out, todo = Counter(), Counter(bill)
        for _ in range(12):
            nxt = Counter()
            for item, n in todo.items():
                r = self.recipes.get(item)
                if item in RAW or not r or r["category"] in ("smelting", "chemistry", "oil-processing") or not r["makes"].get(item):
                    out[item] += n
                    continue
                for ing, amount in r["ing"]:
                    nxt[ing] += n * amount / r["makes"][item]
            todo = nxt
            if not todo:
                break
        return out


def iron_of(raw):
    return sum(raw.get(i, 0) * k for i, k in IRON.items())


class Plan:
    def __init__(self, name, data, graph, world):
        self.name, g = name, graph.get(name)
        if g is None:   # a family of generated plans (config/plan-graph.json "families": prefix -> record)
            g = next((dict(v) for k, v in FAMILIES.items() if name.startswith(k)), None)
        self.known = g is not None
        g = g or {"class": guess_class(name)}
        self.cls = g.get("class", "expansion")
        self.needs, self.tech = list(g.get("needs", [])), list(g.get("tech", []))
        self.gives, self.uses = dict(g.get("gives", {})), dict(g.get("uses", {}))
        self.by, self.optional, self.note = g.get("by"), bool(g.get("optional")), g.get("note", "")
        dfn = field(data, "defense")   # a generated bastion names the plans it holds (bin/defense3 guard)
        if self.cls == "defence" and isinstance(dfn, dict) and isinstance(dfn.get("covers"), list):
            self.gives["covers"] = list(dict.fromkeys(list(self.gives.get("covers") or []) + dfn["covers"]))
        self.ents = data["entities"]
        self.total = len(self.ents)
        self.missing = [e for e in self.ents if not world.stands(e)]
        self.share = 1 - len(self.missing) / self.total if self.total else 1.0
        made = [e for e in self.ents if e["item"] == self.by]
        gone = [e for e in self.missing if e["item"] == self.by]
        self.lost = len(gone) / len(made) if made else (len(self.missing) / self.total if self.total else 0)
        self.dry = sum(1 for e in made if world.status.get(key(e["x"], e["y"]), ("", ""))[1] == "no_minable_resources")
        self.live = (len(made) - len(gone) - self.dry) / len(made) if made else 1 - self.lost
        self.bill = Counter()
        for e in self.missing:
            self.bill[e["item"]] += 1
            for item, n in (e.get("put") or {}).items():
                self.bill[item] += n
        self.raw = world.raw(self.bill)
        self.iron, self.copper = iron_of(self.raw), self.raw.get("copper-plate", 0)
        # Recipes the plan sets that are not researched stop the foreman (build.survey errors).
        self.locked = sorted({e["recipe"] for e in self.missing if "recipe" in e
                              and not world.recipes.get(e["recipe"], {}).get("enabled")})
        # Items nobody can make yet (and the depots do not hold): the plan cannot be finished.
        self.unmade = sorted(i for i in {e["item"] for e in self.missing}
                             if i in world.recipes and not world.recipes[i]["enabled"] and world.depot[i] < self.bill[i])
        self.kw = sum(KW.get(e["item"], 0) for e in self.ents)
        self.kw_missing = sum(KW.get(e["item"], 0) for e in self.missing)
        xs, ys = [e["x"] for e in self.ents] or [0], [e["y"] for e in self.ents] or [0]
        self.box = (min(xs), min(ys), max(xs), max(ys))
        # What the gate reads: the generator's notes, fuel, depots, machines and turrets.
        self.meta = field(data, "x") if isinstance(field(data, "x"), dict) else {}
        self.feeders = [f for f in field(data, "feeders") or [] if isinstance(f, dict)]
        self.depots = [d for d in field(data, "depots") or [] if isinstance(d, dict)]
        fuel = g.get("fuel")
        self.fuel = [fuel] if isinstance(fuel, str) else list(fuel or [])
        self.feeds_from = list(dict.fromkeys(self.needs + [n for n in self.meta.get("needs") or [] if isinstance(n, str)]))
        self.polluters = [(e["x"], e["y"]) for e in self.ents if e["item"] in POLLUTERS]
        self.turret_pts = [(e["x"], e["y"]) for e in self.missing if e["item"] in TURRETS]
        own = [e for e in self.ents if not e.get("replace")]   # an upgrade in place keeps the old machine's feed
        self.burners = Counter(e["item"] for e in own if e["item"] in BURNERS)
        self.furnaces = sum(1 for e in own if e["item"] in FURNACES)
        drills = [e for e in self.ents if e["item"] in DRILLS]
        self.drills = len(drills)
        under = getattr(world, "ore_under", None)
        self.ores = Counter(under(e["x"], e["y"]) for e in drills) if under else Counter()
        furn = [world.status.get(key(e["x"], e["y"]), ("", ""))[1] for e in own if e["item"] in FURNACES]
        self.unfuelled = sum(1 for st in furn if st == "no_fuel") / len(furn) if furn else 0.0

    @property
    def built(self):
        return self.share >= BUILT

    def gain(self, item):
        """Items a minute the missing part of the plan would add."""
        return self.gives.get(item, 0) * self.lost if isinstance(self.gives.get(item, 0), (int, float)) else 0


FAMILIES = {}


def field(data, name):
    """A plan file field that generators write either as JSON or as a JSON string."""
    v = data.get(name)
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return None
    return v


def guess_class(name):
    if name.startswith("defense"):
        return "defence"
    if name.startswith("power"):
        return "power"
    if re.match(r"(mine|iron|coal|copper|steel|brick|stone)", name):
        return "supply"
    return "expansion"


def load(world=None):
    world = world or World()
    graph = json.loads(GRAPH.read_text(encoding="utf-8"))
    FAMILIES.clear()
    FAMILIES.update(graph.get("families", {}))
    plans = {}
    for path in sorted(PLANS.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue  # another agent is writing it
        plans[path.stem] = Plan(path.stem, data, graph["plans"], world)
    # mine-iron-4 stands in for iron-1's drills that have run dry.
    if "mine-iron-4" in plans and "iron-1" in plans:
        plans["mine-iron-4"].gives["iron-plate"] = 30 * plans["iron-1"].dry
    return world, graph, plans


# --- paying ---------------------------------------------------------------------------------

def pay(world, stock, spare, item, n):
    """Take n of an item from the stock, hand-crafting what is missing the way build.Kit does.
    Returns None, or (item, count) that is short. The stock is changed either way."""
    used = min(n, spare[item])
    spare[item] -= used
    n -= used
    got = min(n, stock[item])
    stock[item] -= got
    n -= got
    if n <= 0:
        return None
    r = world.handmade(item)
    if not r or not r["enabled"]:
        return item, n
    runs = math.ceil(n / r["makes"][item])
    spare[item] += runs * r["makes"][item] - n
    for ing, amount in r["ing"]:
        short = pay(world, stock, spare, ing, amount * runs)
        if short:
            return short
    return None


def afford(world, stock, ents, limit=None):
    """How many of the entities, in order, the stock pays for (the foreman cuts a plan at the
    first one it cannot pay). Returns (count, short); the stock is charged for those."""
    spare = Counter()
    for k, e in enumerate(ents):
        if limit is not None and k >= limit:
            return k, None
        saved = (Counter(stock), Counter(spare))
        for item, n in [(e["item"], 1)] + list((e.get("put") or {}).items()):
            short = pay(world, stock, spare, item, n)
            if short:
                stock.clear()
                stock.update(saved[0])
                return k, short
    return len(ents), None


def draw(world, plan):
    """Plates a plan would take from the depots if plates were not the limit."""
    stock = Counter(world.depot)
    for item in ("iron-plate", "copper-plate"):
        stock[item] += 10 ** 6
    before = Counter(stock)
    afford(world, stock, plan.missing)
    return {item: before[item] - stock[item] for item in ("iron-plate", "copper-plate")}


# --- what the log says ----------------------------------------------------------------------

def log_lines(minutes=HOUR):
    """(age in seconds, text) of the director.log lines of the last `minutes`."""
    try:
        lines = LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-3000:]   # physics: about an hour of log
    except OSError:
        return []
    now = time.localtime()
    now_s = now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec
    out = []
    for line in lines:
        m = re.match(r"(\d\d):(\d\d):(\d\d) (.*)", line)
        if not m:
            continue
        age = (now_s - (int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]))) % 86400
        if age <= minutes * 60:
            out.append((age, m[4]))
    return out


def read_log(minutes=HOUR):
    """(stuck, sightings): plans the builders keep failing on and where enemies were seen."""
    stuck, sightings, last, run = {}, [], None, 0
    for age, text in log_lines(minutes):
        b = re.match(r"build (\S+): \d+ builders placing (\d+), (\d+) left", text)
        if b:
            same = (b[1], b[2], b[3])
            run = run + 1 if same == last else 1
            last = same
            if age > minutes * 30:
                pass  # builds older than half the window say nothing about now
            elif run >= 3:   # physics: three rounds of the same entities is a loop, not bad luck
                stuck[b[1]] = f"{run} rounds of the same {b[2]} entities"
            else:
                stuck.pop(b[1], None)
        elif "stopped (place:" in text and last and last[0] in stuck:
            stuck[last[0]] += "; " + text[text.index("(") + 1:text.index(")")].replace("stopped ", "")
        elif text.startswith("enemies near:"):
            for n, x, y in re.findall(r"(\d+) at (-?\d+),(-?\d+)", text):
                sightings.append((int(x), int(y), int(n)))
    return stuck, sightings


LOSS = re.compile(r"sentinel: lost (.+?) near (-?\d+),(-?\d+) to [^;]*; rebuilding from (.+)$")


def read_losses(minutes=ATTACKED):
    """Plans the sentinel rebuilt after a loss in the last `minutes`: {plan: {"lost": n, "at": [(x, y)]}}."""
    out = {}
    for _, text in log_lines(minutes):
        m = LOSS.search(text)
        if not m:
            continue
        lost = sum(int(n) for n in re.findall(r"(\d+) \S+", m[1]))
        for name in (n.strip() for n in m[4].split(":")[0].split(",")):  # "…from A, B: worker names"
            o = out.setdefault(name, {"lost": 0, "at": []})
            o["lost"] += lost
            o["at"].append((int(m[2]), int(m[3])))
    return out


def hot_plans(plans, sightings):
    """Defence plans whose protected ground (or own ground) saw enemies: name -> count."""
    hot = {}
    total = sum(n for _, _, n in sightings)
    for p in plans.values():
        if p.cls != "defence":
            continue
        boxes = [plans[c].box for c in p.gives.get("covers", []) if c in plans and plans[c].share > 0.3]
        seen = sum(n for x, y, n in sightings
                   if any(b[0] - NEAR <= x <= b[2] + NEAR and b[1] - NEAR <= y <= b[3] + NEAR for b in boxes))
        if seen and seen >= ALARM * total:
            hot[p.name] = seen
    return hot


# --- the gate: what may be built at all --------------------------------------------------------

def closure(p, plans):
    """The plans that feed p (its needs and its generator's needs), transitively."""
    seen, todo = [], list(p.feeds_from)
    while todo:
        n = todo.pop(0)
        if n in seen or n not in plans:
            continue
        seen.append(n)
        todo += plans[n].feeds_from
    return seen


def makes_fuel(q):
    return "self" in q.fuel or q.ores.get("coal", 0) > 0 or (isinstance(q.gives.get("coal"), (int, float)) and q.gives["coal"] > 0)


def inputs_missing(p, plans, available):
    """Why the plan's burners or furnaces would stand idle: [reason]. `available(name)` says
    whether a plan stands or is wanted (open)."""
    out = []
    feeders = closure(p, plans)
    if p.burners and not makes_fuel(p) and "carried" not in p.fuel:
        carried = [f for f in p.feeders if f.get("item") in FUELS]
        makers = [n for n in feeders if makes_fuel(plans[n])] + [n for n in p.fuel if n not in ("self", "carried")]
        if not carried and not any(available(n) for n in makers):
            what = ", ".join(f"{n} {i}" for i, n in p.burners.most_common())
            if makers:
                out.append(f"fuel for {what} comes from {', '.join(makers)}, which neither stands nor is wanted")
            else:
                chest = p.meta.get("fuel_chest")
                out.append(f"no fuel source for {what}: "
                           + (f"its fuel chest at ({chest[0]:g},{chest[1]:g}) is filled by nobody" if chest else "no plan it needs makes coal")
                           + "; give it a coal belt (a coal plan in its generator's needs) or name the source in plan-graph `fuel`")
    if p.furnaces and not p.drills and not any(f.get("item") in ORES for f in p.feeders):
        makers = [n for n in feeders if plans[n].drills]
        if not any(available(n) for n in makers):
            out.append(f"no ore for {p.furnaces} furnaces: " + (f"{', '.join(makers)} neither stands nor is wanted" if makers
                                                                  else "no plan it needs mines ore"))
    return out


NEST_SAFE = 200   # tiles from every known nest: the interior (Cover.interior)


class Cover:
    """Turret coverage: standing turrets, the base ring's inside, the turrets of defence plans."""

    def __init__(self, world, plans, perimeter=None, nests=None, attacked=()):
        # Defence v3 (docs/defense-v3.md): turrets stand where the nests are; a machine farther
        # than NEST_SAFE from every known nest is the interior and needs no turret of its own
        # (2026-12-20: v2-purple-1 and v2-yellow-1, 250+ tiles from any nest, were held for
        # "no turret within 24 tiles"). Without a nest list the old rule holds.
        if nests is None:
            try:
                nests = json.loads((ROOT / "runtime" / "threat-nests.json").read_text(encoding="utf-8"))
            except (OSError, ValueError, NameError):
                nests = []
        self.nests = [(n["x"], n["y"]) for n in nests if isinstance(n, dict) and "x" in n]
        # ...unless the losses say otherwise: attack groups go to the pollution, however far
        # (v2-purple-1, 290 tiles from the nests, lost 497 entities in 2 hours; defense3.repeated_plans)
        self.attacked = set(attacked)
        self.grid = {}
        for t in world.turret_xy:
            self.grid.setdefault((math.floor(t[0] / COVER), math.floor(t[1] / COVER)), []).append(t)
        self.planned = {n: p.turret_pts for n, p in plans.items() if p.cls == "defence" and p.turret_pts}
        if perimeter is None:
            try:
                perimeter = json.loads(PERIMETER.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                perimeter = {}
        rings = perimeter.get("rings") or []
        self.edge = {(math.floor(x / CELL), math.floor(y / CELL)) for x, y in (rings[0]["edge"] if rings else [])}
        self.rows, self.cols = {}, {}
        for cx, cy in self.edge:
            self.rows.setdefault(cy, []).append(cx)
            self.cols.setdefault(cx, []).append(cy)

    def inside(self, pt):
        """Inside the base ring (its outline stands or is the perimeter's business)."""
        cx, cy = math.floor(pt[0] / CELL), math.floor(pt[1] / CELL)
        if (cx, cy) in self.edge:
            return True
        r, c = self.rows.get(cy, ()), self.cols.get(cx, ())
        return any(a < cx for a in r) and any(a > cx for a in r) and any(a < cy for a in c) and any(a > cy for a in c)

    def standing(self, pt):
        gx, gy = math.floor(pt[0] / COVER), math.floor(pt[1] / COVER)
        return any(math.dist(pt, t) <= COVER for dx in (-1, 0, 1) for dy in (-1, 0, 1) for t in self.grid.get((gx + dx, gy + dy), ()))

    def interior(self, pt):
        return bool(self.nests) and all(math.dist(pt, n) > NEST_SAFE for n in self.nests)

    def exposed(self, p):
        return [pt for pt in p.polluters if not self.inside(pt) and not self.standing(pt)
                and (p.name in self.attacked or not self.interior(pt))]

    def defenders(self, p, pts, plans):
        """(defence plans that cover the points, the points none covers). The site plan named
        after p and plans that list p in `covers` come first, then the fewest that cover the rest."""
        out = [n for n, d in plans.items() if d.cls == "defence" and d.missing and n != p.name
               and (n == "defense-site-" + p.name or p.name in (d.gives.get("covers") or []))]

        def covered(n, q):
            return any(math.dist(q, t) <= COVER for t in self.planned.get(n, ()))
        # A defence plan that lists p in `covers` vouches for all of it: a bastion faces the nests
        # and holds what stands behind it, wherever its turrets are (docs/defense-v3.md; the NW
        # black-start unit was held for 4 drills 30 tiles behind bastion-nw1, 2026-12-20).
        if any(p.name in (plans[n].gives.get("covers") or []) for n in out):
            return out, []
        left = [q for q in pts if not any(covered(n, q) for n in out)]
        while left:
            best = max(self.planned, key=lambda n: sum(1 for q in left if covered(n, q)), default=None)
            if best is None or not any(covered(best, q) for q in left):
                break
            out.append(best)
            left = [q for q in left if not covered(best, q)]
        return out, left


# --- builders' supply -------------------------------------------------------------------------

def builder_supply(world, graph, plans, wanted):
    """Iron the builders can draw in the next hour against what the wanted plans cost.
    `wanted`: plan names in priority order."""
    tap, taps, stranded, stranded_tap = graph["depots"]["iron-plate"]["tap"], {}, {}, 0.0

    def live_iron(q):
        v = q.gives.get("iron-plate", 0)   # furnaces without fuel make nothing
        return v * max(0.0, q.live) * (1 - q.unfuelled) if isinstance(v, (int, float)) else 0
    for p in plans.values():
        chests = [d for d in p.depots if d.get("item") == "iron-plate" and d.get("chest")]
        if not chests or p.share <= 0.5:
            continue
        source = sum(live_iron(plans[n]) for n in p.feeds_from if n in plans) if p.meta.get("kind") == "tap" else live_iron(p)
        rate = min(p.meta.get("depot_intake") or source, source)
        if all(key(*d["chest"]) in world.registered for d in chests):
            tap += rate
            taps[p.name] = round(rate)
        else:
            held = sum(world.chests.get(key(*d["chest"]), {}).get("iron-plate", 0) for d in chests)
            stranded[p.name] = {"chests": len(chests), "iron": held, "per_min": round(rate)}
            stranded_tap += rate
    need, ents = 0.0, 0
    for n in wanted:
        p = plans[n]
        if not p.missing or ents > HOUR * ROUND * TEAMS:
            continue
        ents += len(p.missing)
        need += p.iron
    stock = world.depot["iron-plate"]
    have = stock + tap * HOUR
    return {"stock": stock, "tap": round(tap), "taps": taps, "need_hour": round(need), "have_hour": round(have),
            "short": have < need, "minutes": round(HOUR * have / need) if need else None,
            "stranded": stranded, "stranded_tap": round(stranded_tap)}


def supply_plans(graph, plans):
    """Plans that fill the builders' depots, and the plans that feed those."""
    names = set(BUILDER_SUPPLY) | set(graph.get("budget", {}).get("builder_supply") or [])
    names |= {n for n, p in plans.items() if any(d.get("item") == "iron-plate" for d in p.depots)}
    names |= {n for n, p in plans.items() if p.cls == "supply" and isinstance(p.gives.get("steel-plate"), (int, float))}
    for n in list(names):
        if n in plans:
            names |= set(closure(plans[n], plans))
    return names & set(plans)


# --- income ---------------------------------------------------------------------------------

def income(world, graph, plans):
    """What the factory makes and where it goes, per minute."""
    made = {i: world.rate(f"made:{i}", 120) for i in ("iron-plate", "copper-plate", "steel-plate", "stone-brick", "stone", "coal", "iron-ore")}
    # A mine whose belt is backed up makes less than it could: count what stands, at four fifths.
    measured, design = dict(made), Counter()
    for p in plans.values():
        if p.cls == "supply" and p.share > 0.3:
            for item, n in p.gives.items():
                if isinstance(n, (int, float)) and p.name != "mine-iron-4":
                    design[item] += n * max(0.0, p.live)
    for item in ("iron-plate", "copper-plate"):
        made[item] = max(made[item], 0.8 * design[item])
    rows = Counter()
    for recipe, status, n in world.db.execute(
            "select recipe, status, count(*) from machine where type = 'assembling-machine' group by 1, 2"):
        rows[(recipe, "starved" if status == "item_ingredient_shortage" else "full" if status == "full_output" else "ok")] += n
    labs = dict(world.db.execute("select status, count(*) from machine where type = 'lab' group by 1"))
    packs = {p: world.rate(f"made:{p}") for p in PACK_LEVEL}
    used = {p: world.rate(f"used:{p}") for p in PACK_LEVEL}
    cfg = graph["budget"]
    demand = Counter()
    for p in plans.values():
        if p.share > 0.5:
            for item, n in p.uses.items():
                demand[item] += n
    net = {}
    for item in ("iron-gear-wheel", "copper-cable", "electronic-circuit", "inserter", "transport-belt"):
        net[item] = max(0.0, world.rate(f"made:{item}", 900) - world.rate(f"used:{item}", 900))
    drills = Counter(s for n, s in world.status.values() if n == "electric-mining-drill")
    furnaces = Counter(s for n, s in world.status.values() if n in ("stone-furnace", "steel-furnace"))
    return {"made": made, "measured": measured, "design": dict(design), "rows": rows, "labs": labs, "packs": packs, "packs_used": used, "demand": dict(demand), "net": net,
            "science": min(used["automation-science-pack"], used["logistic-science-pack"]),
            "science_target": cfg["science_target"], "drills": dict(drills), "furnaces": dict(furnaces),
            "power_kw": world.rate("power:used_kw", 600), "capacity_kw": world.rate("power:capacity_kw", 30),
            "evolution": world.rate("evolution", 30)}


def binding(world, graph, plans, inc):
    """Which plate is short: {item: reason}. Iron is short when the mine gives less than the
    rows and the builders' tap take; copper when its depots run low."""
    out = {}
    for item in ("iron-plate", "copper-plate"):
        tap = graph["depots"][item]["tap"]
        want = inc["demand"].get(item, 0) + tap
        have = inc["made"][item]
        # Growth is the standing order (CLAUDE.md "Judge for yourself"): income is short until it
        # is `growth` times what today's rows and builders take, so the next mine and furnace
        # column are always being built and nobody has to ask for them.
        growth = graph["budget"].get("growth", 1.0)
        if have < want * growth or (have < want * 1.05 and world.depot[item] < graph["depots"][item]["cap"] * 0.5):
            out[item] = (f"{have:.0f}/min made, rows {inc['demand'].get(item, 0):.0f} + builders {tap} wanted"
                         f" x{growth:g} growth, depots hold {world.depot[item]}")
    return out


# --- the order ------------------------------------------------------------------------------

def propose(world, graph, plans, inc=None, all_tech=False):
    """The build order (plans by weight, needs first, power stages ahead of the load). Returns
    (order, reasons, later) with later = {plan: why it is left out}. With `all_tech`, plans
    that wait for research are ranked too (for the simulation)."""
    a = assess(world, graph, plans, inc, all_tech)
    return a["order"], a["reasons"], a["later"]


def assess(world, graph, plans, inc=None, all_tech=False, pins=None):
    """Everything the scheduler decides: {"order", "reasons", "later", "weights", "tiers",
    "urgent", "held", "supply", "exposed"}. weights = {plan: priority weight} of every plan
    that may be built now (open); later = the plans held, with the reason."""
    inc = inc or income(world, graph, plans)
    stuck, sightings = read_log()
    losses = read_losses()
    hot = hot_plans(plans, sightings)
    short = binding(world, graph, plans, inc)
    reasons, later, tier, within = {}, {}, {}, {}
    if pins is None:
        try:
            from .autopilot import read_pins
            pins = read_pins()
        except Exception:
            pins = {}
    boost = {n: float(w) for n, w in (pins.get("weights") or {}).items() if isinstance(w, (int, float))}
    try:   # the operator's pins and the plans the director's parts asked for (no queue file)
        from .autopilot import wanted
        asked = wanted(pins)
    except Exception:
        asked = {"admit": set(), "urgent": [], "hold": set()}
    # A defence plan that guards only held plans is held with them: the loss guard wrote ten
    # bastions for the held north plant and their builders walked 1,100 tiles through nests
    # (40 workers lost in 10 minutes, 2026-12-21).
    # hold_area in the pins: [[x1, y1, x2, y2], ...]; a plan that reaches into one is held (ground
    # walkers cannot reach until the nests on the way are cleared).
    held_with = {}
    for n, q in plans.items():
        box = getattr(q, "box", None)
        if not box:
            continue
        for a in pins.get("hold_area") or []:
            if box[0] <= a[2] and box[2] >= a[0] and box[1] <= a[3] and box[3] >= a[1]:
                held_with[n] = "reaches into a held area of config/queue-pins.json (%s)" % ", ".join(f"{v:g}" for v in a)
    gone = set(asked["hold"]) | set(held_with)
    more = True
    while more:
        more = False
        for n, q in plans.items():
            cov = q.gives.get("covers") or []
            if n not in gone and q.cls == "defence" and cov and all(c in gone for c in cov):
                held_with[n] = "guards only held plans (" + ", ".join(cov[:3]) + ")"
                gone.add(n)
                more = True
    names = list(graph["plans"]) + [n for n in plans if n not in graph["plans"]]
    position = {n: i for i, n in enumerate(names)}
    goal_left = sum(world.tech[t]["units"] for t in needed_techs(world, graph.get("goal", "")) if not world.tech[t]["done"])

    def tech_missing(p):
        return [t for t in p.tech if t in world.tech and not world.tech[t]["done"]]

    def tech_units(p):
        todo, seen = tech_missing(p), set()
        while todo:
            t = todo.pop()
            if t not in seen and t in world.tech and not world.tech[t]["done"]:
                seen.add(t)
                todo += world.tech[t]["requires"]
        return sum(world.tech[t]["units"] for t in seen)
    soon = []

    # Materials only machines make: a plan that needs more than the depots hold waits for a maker.
    makers = {}
    for p in plans.values():
        for item, n in p.gives.items():
            if isinstance(n, (int, float)) and item in ("steel-plate", "stone-brick", "stone"):
                makers.setdefault(item, []).append(p.name)
    wanted = Counter()
    optional = set()

    def put(name, t, f, why):
        tier[name], within[name], reasons[name] = t, max(0.0, min(1.0, f)), why

    for name in names:
        p = plans.get(name)
        if not p:
            continue
        if p.optional and not p.built:
            optional.add(name)
            later[name] = "optional" + (f" ({p.note})" if p.note else "")
        if name in asked["hold"]:
            later[name] = "held by config/queue-pins.json"
            continue
        if name in held_with:
            later[name] = held_with[name]
            continue
        if not p.known and not p.built and name not in asked["admit"] and not name.startswith("robots-ring"):
            later[name] = "not in config/plan-graph.json (plans or families) and not asked for: add it there"
            continue
        state = f"{p.total - len(p.missing)}/{p.total}"
        if not p.missing:
            put(name, "keep", 1.0 - CLASS_RANK[p.cls] / len(CLASS_RANK), f"keep [{p.cls}] stands {state}; listed so that losses are rebuilt")
            continue
        waits = tech_missing(p) or p.locked or p.unmade
        if waits and not p.built and not all_tech:
            later[name] = "research: " + ", ".join(tech_missing(p) or p.locked or p.unmade)
            if p.cls == "science" and tech_units(p) <= SOON * goal_left:
                soon.append(name)
                later[name] += f" ({tech_units(p)} units away: its steel and bricks are ordered now)"
            optional.discard(name)
            continue
        cost = f"{p.iron:.0f} iron, {p.copper:.0f} copper for {len(p.missing)} entities"
        rich = Counter(world.depot)
        rich.update({"iron-plate": 10 ** 6, "copper-plate": 10 ** 6})
        k, stop = afford(world, rich, p.missing)
        if stop:
            cost += f"; with all the plates it still stops after {k}: {stop[1]:.0f} {stop[0]} not in the depots"
        if name.startswith("robots-") and not waits:
            put(name, "robots", 1.0, f"robots [{p.cls}] {state}: the next roboport ring; robots build it, then the plans inside it")
        elif name in stuck:
            put(name, "last", 1.0, f"last [{p.cls}] {state}: builders keep failing ({stuck[name]}); look at it by hand")
        elif p.built:
            loss = ", ".join(f"-{p.gain(i):.0f} {i}/min" for i in p.gives if p.gain(i) >= 1)
            put(name, "repair", max(p.lost, 1 - p.share), f"repair [{p.cls}] {state}" + (f", {loss}" if loss else "") + f"; {cost}")
        elif p.cls == "defence" and name in hot:
            put(name, "defend", hot[name] / max(hot.values()), f"defend {state}: {hot[name]} enemies seen on its ground in the last hour; {cost}")
        elif p.cls == "supply" and any(p.gain(i) > 0 for i in short):
            item = next(i for i in short if p.gain(i) > 0)
            payback = (p.iron + p.copper) / p.gain(item)
            put(name, "income", 1.0 / (1.0 + payback / HOUR), f"income {state}: +{p.gain(item):.0f} {item}/min ({short[item]}); "
                f"{cost}, pays back in {payback:.1f} min")
        elif p.cls in ("supply", "expansion") and (fed := next((n for n in p.needs if n in plans and plans[n].cls == "science"
                                                 and plans[n].built and not plans[n].missing), None)):
            # A feed of a science cell that stands: the cell makes nothing without it (2026-12-20:
            # v2-purple-1 stood complete, its stone and brick feeds ranked "rest", no purple; an oil
            # field is an expansion: oil-f-m325-1263 ranked "rest" under a standing oil-block-2).
            put(name, "path", 1.0, f"path {state}: feeds {fed}, which stands and waits for it; {cost}")
        elif p.cls == "science":
            put(name, "path", 1.0 - position[name] / len(names), f"path {state}: science chain to the rocket" + (f" ({p.note})" if p.note else "") + f"; {cost}")
        else:
            why = {"defence": "no enemies on its ground yet", "supply": "its resource is not short now",
                   "power": "the plant has room", "expansion": "after the science chain"}[p.cls]
            put(name, "rest", 1.0 - CLASS_RANK[p.cls] / len(CLASS_RANK), f"rest [{p.cls}] {state}: {why}; {cost}")

    # The first unbuilt maker of steel, bricks or stone that wanted plans wait for is raised.
    for name in [n for n, t in tier.items() if t not in ("rest", "last", "keep") and plans[n].missing] + soon:
        for item in makers:
            if plans[name].raw.get(item, 0) > world.depot[item]:
                wanted[item] += plans[name].raw[item]
    for item, need in wanted.items():
        name = next((n for n in sorted(makers[item], key=position.get) if plans[n].lost > 0), None)
        if name in tier and tier[name] == "rest":
            tier[name] = "supplies"
            reasons[name] = reasons[name].replace("rest [supply]", "supplies").replace(
                "its resource is not short now", f"{need:.0f} {item} wanted by queued plans and plans near their research, depots hold {world.depot[item]}")

    def is_open(n):
        return n in tier and n not in later

    def available(n):
        return n in plans and (plans[n].built or is_open(n))

    # Gate 1: burners need fuel and furnaces ore from a plan that stands or is wanted.
    held = {}
    changed = True
    while changed:
        changed = False
        for name in [n for n in tier if is_open(n) and plans[n].missing and not plans[n].built]:
            why = inputs_missing(plans[name], plans, available)
            if why:
                later[name] = "held: " + "; ".join(why)
                held[name] = later[name]
                changed = True

    # Standing plans whose burners have no fuel: nothing to hold, but the operator must know.
    idle = {}
    for name, p in plans.items():
        if p.share > 0.5 and (p.burners or p.furnaces):
            why = inputs_missing(p, plans, available)
            if why or p.unfuelled > HOLD:
                idle[name] = "; ".join(why) or f"{p.unfuelled:.0%} of its furnaces have no fuel"

    # Gate 2: machines outside turret coverage need a defence plan, wanted with them (same
    # weight); a new plan with none is held. Attacked plans and their defenders go first.
    from .defense3 import repeated_plans
    cover = Cover(world, plans, attacked=repeated_plans(path=LOG))
    exposed, guards = {}, {}
    for name in [n for n in tier if is_open(n) and plans[n].cls != "defence"]:
        p = plans[name]
        pts = cover.exposed(p)
        hit = losses.get(name)
        if hit:
            pts = pts + [q for q in hit["at"] if not cover.standing(q)]
        if not pts:
            continue
        dfn, left = cover.defenders(p, pts, plans)
        exposed[name] = {"machines": len(p.polluters), "exposed": len(pts), "uncovered": len(left), "defenders": dfn}
        # A plan that partly stands is a site we have: its repair is never held (that deadlocked
        # coal-nw-1 after an attack, and coal-nw-2 at 37% after the 2026-12-20 blackout, with the
        # whole base dark for want of its boilers); its defence is wanted with it all the same.
        if left and p.share <= SITE_SHARE and len(left) > HOLD * max(1, len(p.polluters)) and all(available(n) for n in p.needs if n in plans):
            later[name] = (f"held: {len(left)} of its {len(p.polluters)} machines have no turret standing or planned within {COVER} tiles"
                           f" and no defence plan covers them: `bin/defense site {name} --save` (defence agent)"
                           + (f"; {', '.join(dfn)} cover the rest" if dfn else ""))
            held[name] = later[name]
            continue
        for d in dfn:
            if d in later and (d in optional or later[d] == "optional"):
                later.pop(d)
            if d in plans and plans[d].missing and d not in later:
                guards.setdefault(d, []).append(name)
                if d not in tier:
                    put(d, "defend", 1.0, "")

    urgent = []
    for name, hit in sorted(losses.items(), key=lambda kv: -kv[1]["lost"]):
        if name not in plans:
            continue
        for d in exposed.get(name, {}).get("defenders", []):
            if d in tier and d not in later and plans[d].missing:
                urgent.append(d)
        if plans[name].missing and is_open(name):
            urgent.append(name)
            put(name, "urgent", 1.0, f"urgent: under attack, {hit['lost']} entities lost in the last {ATTACKED:.0f} min; " + reasons.get(name, ""))
    # Power-critical repairs go before everything: a plan that fuels or wires the boilers and has
    # lost a piece of that chain (agent/powercrit.py). 2026-12-20: three poles of coal-nw-mine
    # were lost, 12 coal drills went dark and the base fell from 54 to 5 MW while the plan waited.
    crit = power_repairs(world, plans, losses)
    for name in sorted(crit, key=lambda n: -crit[n]):
        if plans[name].missing and is_open(name):
            urgent.insert(0, name)
            put(name, "urgent", 1.0, f"urgent: power-critical, {crit[name]} entities the boilers hang on are missing"
                f" (bin/powercrit); " + reasons.get(name, ""))
    urgent = list(dict.fromkeys(urgent))
    for name in asked["urgent"]:   # pinned first, or forced urgent (guard, power at its limit, return chests)
        if name in plans and plans[name].missing and is_open(name) and name not in urgent:
            urgent.append(name)
            put(name, "urgent", 1.0, "urgent: asked for first (queue-pins first or forced); " + reasons.get(name, ""))
    urgent = list(dict.fromkeys(urgent))

    # Builders' supply: when the depots and their taps cannot pay the next hour, the plans that
    # fill them rise above income and the science chain.
    order0 = sorted([n for n in tier if is_open(n)], key=lambda n: -TIER.get(tier[n], 0) * (0.5 + 0.5 * within[n]))
    supply = builder_supply(world, graph, plans, order0)
    if supply["short"]:
        for name in supply_plans(graph, plans):
            if is_open(name) and plans[name].missing and TIER.get(tier[name], 1) < TIER["supply"]:
                tier[name] = "supply"
                reasons[name] = (f"supply {plans[name].total - len(plans[name].missing)}/{plans[name].total}: fills the builders' depots, "
                                 f"which pay {supply['have_hour']} of the {supply['need_hour']} iron the wanted plans take in an hour; "
                                 + reasons[name].split(": ", 1)[-1])

    # Weights; a defence plan weighs as much as the heaviest plan it defends, a plan another needs as much as that plan.
    weight = {n: TIER.get(tier[n], 0) * (0.5 + 0.5 * within[n]) * boost.get(n, 1.0) for n in tier if is_open(n) and plans[n].missing}
    for n in urgent:
        weight[n] = max(weight.get(n, 0), TIER["urgent"])
        tier[n] = "urgent"
    for d, owners in guards.items():
        if d in weight:
            top = max((weight.get(o, 0) for o in owners), default=0)
            weight[d] = max(weight[d], top)
            if not reasons.get(d, "").startswith("defends"):
                reasons[d] = (f"defends {', '.join(owners)}: covers machines with no turret near them"
                              + (f" ({exposed[owners[0]]['exposed']} exposed)" if owners[0] in exposed else "")
                              + (f"; {reasons[d]}" if reasons.get(d) else f"; {plans[d].iron:.0f} iron for {len(plans[d].missing)} entities"))
            if d in urgent:
                reasons[d] = "urgent: " + reasons[d]
    for _ in range(len(weight)):
        moved = False
        for n in list(weight):
            for need in plans[n].needs:
                if need in weight and weight[need] < weight[n] and tier.get(n) != "last":
                    weight[need] = weight[n]
                    moved = True
        if not moved:
            break

    # The order for the foreman of today: kept plans first (so losses are rebuilt), then by weight.
    def rank(n):
        if n in urgent:
            return (0, urgent.index(n), 0)
        if tier[n] == "keep":
            return (1, -within[n], position.get(n, 0))
        return (2, -weight.get(n, 0), CLASS_RANK[plans[n].cls] if plans[n].cls != "defence" else -1, position.get(n, 0))
    order = sorted([n for n in tier if is_open(n)], key=rank)
    later = {n: w for n, w in later.items() if n not in order}

    # A plan goes after the plans it needs; one whose need cannot be built waits with it.
    changed = True
    while changed:
        changed = False
        for name in list(order):
            for need in plans[name].needs + [d for d, o in guards.items() if name in o]:
                if need not in plans or plans[need].built and need not in order:
                    continue
                if need not in order:
                    if plans[name].built or need in guards:
                        continue
                    order.remove(name)
                    later[name] = f"waits for {need} ({later.get(need, 'not queued')})"
                    weight.pop(name, None)
                    changed = True
                    break
                if plans[need].built or tier.get(name) == "last":
                    continue
                i, j = order.index(name), order.index(need)
                if j > i and tier.get(need) != "last":
                    order.insert(i, order.pop(j))
                    reasons[need] += f" | before {name}, which needs it"
                    changed = True
            if changed:
                break

    # Power: a stage goes in before the plan whose load the plant could not carry, and weighs as much.
    capacity = inc["capacity_kw"]
    load_kw = sum(p.kw - p.kw_missing for p in plans.values()) * LOAD
    stages = [n for n in order if plans[n].cls == "power" and plans[n].missing and not plans[n].built]
    for name in list(order):
        p = plans[name]
        if p.cls == "power":
            capacity += p.gives.get("mw", 0) * 1000 * p.lost if p.missing else 0
            continue
        load_kw += p.kw_missing * LOAD
        if load_kw > capacity and stages:
            stage = stages.pop(0)
            if order.index(stage) > order.index(name):
                order.remove(stage)
                order.insert(order.index(name), stage)
                tier[stage] = "power"
                weight[stage] = max(weight.get(stage, 0), weight.get(name, 0), TIER["power"])
                reasons[stage] = (f"power {plans[stage].total - len(plans[stage].missing)}/{plans[stage].total}: "
                                  f"with {name} the load is {load_kw / 1000:.1f} MW at {LOAD:.0%} of design, the plant makes "
                                  f"{capacity / 1000:.1f} MW; {plans[stage].iron:.0f} iron")
                capacity += plans[stage].gives.get("mw", 0) * 1000
    for n in order:
        reasons.setdefault(n, "")
    return {"order": order, "reasons": reasons, "later": later, "weights": {n: round(w, 4) for n, w in weight.items() if n in order},
            "tiers": {n: tier[n] for n in order}, "urgent": [n for n in urgent if n in order], "held": held,
            "supply": supply, "exposed": exposed, "losses": losses, "idle": idle}


def power_repairs(world, plans, attacked=()):
    """{plan: critical entities missing} of the standing plans the boilers hang on (agent/powercrit.py);
    {} when the analysis fails (the scheduler goes on without it)."""
    try:
        from . import powercrit
        out = powercrit.compute(world, {n: p.ents for n, p in plans.items()}, ttl=120, attacked=set(attacked))
        return {n: k for n, k in powercrit.repairs(out).items() if n in plans}
    except Exception:
        return {}


# --- allocation: materials split by weight ----------------------------------------------------

def split(want, weights, pool, unit=None):
    """Share `pool` of one item among plans in proportion to weight, none above what it wants.
    A share smaller than the plan's smallest useful amount (`unit`, default 1) goes back to
    the pool for the others: a plan that cannot use anything gets nothing and blocks nobody.
    Returns {plan: n} (whole numbers)."""
    unit = unit or {}
    left = {p: w for p, w in want.items() if w > 0 and weights.get(p, 0) > 0}
    out = {}
    while left and pool >= 1:
        total = sum(weights[p] for p in left)
        share = {p: pool * weights[p] / total for p in left}
        full = [p for p in left if share[p] >= left[p]]
        if full:
            for p in full:
                out[p] = out.get(p, 0) + left[p]
                pool -= left.pop(p)
            continue
        small = [p for p in left if share[p] < min(left[p], unit.get(p, 1))]
        if small:
            left.pop(min(small, key=lambda p: (weights[p], p)))
            continue
        for p in left:
            out[p] = out.get(p, 0) + share[p]
        break
    return {p: int(n) for p, n in out.items() if int(n) > 0}


def allocate(plans, weights, stock, raw=None, builders=TEAMS * 6, first=()):
    """Split the depots' stock among the open plans by weight.

    plans    {name: Plan} (uses .bill, .missing), weights {name: w} (assess()["weights"])
    stock    {item: n} in the depots (plus what arrives during the round, if the caller adds it)
    raw      bill -> plates (World.raw); without it only what the depots hold as such is split
    builders workers to share among the plans that got something (whole numbers)
    Returns {"plans": {name: {item: n}}, "builders": {name: n}, "short": {name: {item: n}}}.

    First every item a plan places is split as it stands in the depots; what a plan cannot get
    that way is turned into plates (hand crafting, as build.Kit does) and the plates are split.
    """
    names = [n for n in sorted(weights, key=lambda n: -weights[n]) if n in plans and plans[n].missing]
    got = {n: Counter() for n in names}
    short = {}
    items = {i for n in names for i in plans[n].bill}
    for item in sorted(items):
        want = {n: plans[n].bill.get(item, 0) for n in names}
        for n, k in split(want, weights, stock.get(item, 0)).items():
            got[n][item] += k
    plates = Counter()
    rest = {}
    for n in names:
        miss = Counter({i: k - got[n][i] for i, k in plans[n].bill.items() if k > got[n][i]})
        rest[n] = Counter(raw(miss)) if raw and miss else Counter()
        if miss and not raw:
            short[n] = dict(miss)
    pool = Counter({i: max(0, stock.get(i, 0) - sum(got[n][i] for n in names)) for i in {i for r in rest.values() for i in r}})
    for item in sorted(pool):
        want = {n: math.ceil(rest[n].get(item, 0)) for n in names}
        unit = {}
        for n in names:   # the plates of the plan's cheapest entity: less builds nothing
            cheapest = min((raw(Counter({e["item"]: 1})).get(item, 0) for e in plans[n].missing[:20]), default=0) if raw else 0
            unit[n] = max(1, math.ceil(cheapest))
        given = split(want, weights, pool[item], unit)
        for n in names:
            got[n][item] += given.get(n, 0)
            if want[n] > given.get(n, 0):
                short.setdefault(n, {})[item] = want[n] - given.get(n, 0)
    served = [n for n in names if sum(got[n].values()) > 0]
    crew = {}
    if served and builders:
        total = sum(weights[n] for n in served)
        exact = {n: builders * weights[n] / total for n in served}
        crew = {n: int(v) for n, v in exact.items()}
        for n in sorted(served, key=lambda n: -(exact[n] - crew[n]))[:builders - sum(crew.values())]:
            crew[n] += 1
        # The urgent plans (`first`, in order) get a builder each before the split's rounding
        # gives the last ones away: with 8 free builders and 20 plans of weight 1.0 the split gave
        # coal-nw-mine, first in the queue and the boilers' only coal, none for 20 minutes (2026-12-20).
        for n in [n for n in first if n in served and not crew.get(n)]:
            if sum(crew.values()) >= builders:
                donors = [d for d in crew if crew[d] > 0 and d not in first]
                if not donors:
                    break
                d = min(donors, key=lambda d: (weights[d], -crew[d], d))
                crew[d] -= 1
            crew[n] = 1
        crew = {n: k for n, k in crew.items() if k}
    return {"plans": {n: dict(+got[n]) for n in served}, "builders": crew, "short": short}


def allocation(world=None, graph=None, plans=None, a=None, builders=TEAMS * 6, stock=None, skip=()):
    """For the builders' loop: assess and allocate in one call (about 0.3 s, no RCON).
    `stock` defaults to the depots as runtime/world.db has them. `skip`: plans the foreman
    found with nothing to place; they get no builders (2026-12-20: 9 free builders all went to
    9 such plans, nobody built for half an hour)."""
    if plans is None:
        world, graph, plans = load(world)
    a = a or assess(world, graph, plans)
    weights = {n: w for n, w in a["weights"].items() if n not in skip}
    out = allocate(plans, weights, stock if stock is not None else dict(world.depot), world.raw, builders, [n for n in a["urgent"] if n not in skip])
    out.update(weights=a["weights"], tiers=a["tiers"], held=a["held"], urgent=a["urgent"], supply=a["supply"],
               time=int(time.time()))
    return out


# --- simulation -----------------------------------------------------------------------------

def simulate(world, graph, plans, order, minutes=60, strict=False, grant=None, inc=None):
    """Depot stock minute by minute under the foreman's rules. Returns (events, trace, end)."""
    inc = inc or income(world, graph, plans)
    cfg, depots = graph["budget"], graph["depots"]
    stock = Counter(world.depot)
    stock.update(grant or {})
    made = dict(inc["made"])
    demand = Counter(inc["demand"])
    left = {n: list(plans[n].missing) for n in order if n in plans}
    done_tech = {t for t, v in world.tech.items() if v["done"]}
    goal = needed_techs(world, graph["goal"])
    research = {t: world.tech[t]["units"] for t in goal if t not in done_tech}
    packs = {"automation-science-pack", "logistic-science-pack"}
    for p in plans.values():
        if p.gives.get("pack") and not p.missing:
            packs.add(p.gives["pack"])
    events, trace, pending, started, waiting, starved = [], [], [], {}, None, {}
    net0 = sum(inc["net"].get(i, 0) * k for i, k in (("iron-gear-wheel", 2), ("electronic-circuit", 1), ("inserter", 4), ("transport-belt", 1.5)))

    def ready(p):
        if p.locked or p.unmade:
            return all(t in done_tech for t in p.tech) and bool(p.tech)
        return all(t in done_tech for t in p.tech if t in world.tech)

    for minute in range(1, minutes + 1):
        for when, name in [x for x in pending if x[0] <= minute]:
            pending.remove((when, name))
            p = plans[name]
            for item, n in p.gives.items():
                if isinstance(n, (int, float)) and item in made:
                    made[item] += n * p.lost
            for item, n in p.uses.items():
                if p.share <= 0.5:
                    demand[item] += n
            if p.gives.get("pack"):
                packs.add(p.gives["pack"])
            if p.gives.get("trigger") and p.gives["trigger"] not in done_tech:
                done_tech.add(p.gives["trigger"])
                research.pop(p.gives["trigger"], None)
                events.append((minute, "tech", p.gives["trigger"], f"set off by {name}"))
        # the depots fill first (their chests sit at the head of the lanes), the rows get the rest
        took = {}
        for item, d in depots.items():
            took[item] = max(0, min(made.get(item, 0), d["tap"], d["cap"] - stock[item]))
            stock[item] += took[item]
        rest = made["iron-plate"] - took["iron-plate"]
        science = max(0.0, min(cfg["science_target"], rest / cfg["science_iron"],
                               (made["copper-plate"] - took["copper-plate"]) / 2.5))
        spare = max(0.0, rest - science * cfg["science_iron"] - sum(n for i, n in demand.items() if i == "iron-plate") + inc["demand"].get("iron-plate", 0))
        # what the item rows put into their chests, scaled with the iron left over for them
        scale = min(3.0, spare / net0) if net0 > 1 else (1.0 if spare > 50 else 0.0)
        for item, n in inc["net"].items():
            stock[item] += int(n * min(scale, 3.0)) if stock[item] < max(world.depot[item], 800) else 0
        # research
        units = science
        for tech in sorted(research, key=lambda t: (max((PACK_LEVEL.index(k) for k in world.tech[t]["packs"] if k in PACK_LEVEL), default=0), world.tech[t]["units"])):
            v = world.tech[tech]
            if v["trigger"] or not all(r in done_tech for r in v["requires"]) or not set(v["packs"]) <= packs:
                continue
            research[tech] -= units
            if research[tech] <= 0:
                del research[tech]
                done_tech.add(tech)
                events.append((minute, "tech", tech, "researched"))
            break
        # the foreman: one team, the first unfinished plan
        built_now, waiting = None, None
        for name in order:
            if name not in left or not left[name]:
                continue
            p = plans[name]
            if not ready(p):
                continue  # the survey fails: the foreman logs it and goes on
            trial = Counter(stock)
            k, short = afford(world, trial, left[name], ROUND)
            if k < min(WORTH, len(left[name])):
                waiting = waiting or (name, f"short of {short[1]:.0f} {short[0]}" if short else "waiting")
                if not strict and minute - starved.setdefault(name, minute) >= STARVED:
                    continue  # it has waited long enough: the plans behind it get a turn
                break
            starved.pop(name, None)
            stock = trial
            started.setdefault(name, minute)
            del left[name][:k]
            built_now = (name, k)
            if not left[name]:
                events.append((minute, "paid", name, f"started at {started[name]} min"))
                pending.append((minute + RAMP, name))
            break
        trace.append({"minute": minute, "iron": stock["iron-plate"], "copper": stock["copper-plate"],
                      "steel": stock["steel-plate"], "made_iron": made["iron-plate"], "science": science,
                      "built": built_now, "waiting": waiting})
    end = {"left": {n: len(v) for n, v in left.items() if v}, "waiting": waiting, "stock": stock,
           "made": made, "research_left": sum(research.values()), "techs_left": len(research)}
    return events, trace, end


def needed_techs(world, goal):
    out, todo = set(), [goal]
    while todo:
        t = todo.pop()
        if t in out or t not in world.tech:
            continue
        out.add(t)
        todo += world.tech[t]["requires"]
    return out


# --- budget ---------------------------------------------------------------------------------

def budget(world, graph, plans, inc=None):
    """Who may take what from the depots now."""
    inc = inc or income(world, graph, plans)
    cfg, depots = graph["budget"], graph["depots"]
    try:
        queue = [n for n in json.loads(QUEUE.read_text(encoding="utf-8")) if n in plans]
    except (OSError, ValueError):
        queue = []
    heads, ahead = [], 0   # the plans of the builders' next round or two
    for n in queue:
        if plans[n].missing and n not in read_log()[0] and not plans[n].locked and ahead < ROUND and len(heads) < TEAMS:
            heads.append(n)
            ahead += len(plans[n].missing)
    reserve = Counter()
    for name in heads:
        for item, n in draw(world, plans[name]).items():
            reserve[item] += n
    reserve = {item: int(min(n, depots[item]["cap"] * 0.5)) for item, n in reserve.items() if n > 0}
    short = binding(world, graph, plans, inc)
    stuck = read_log()[0]

    def hurts(p):
        if p.name in stuck or not (p.built and p.missing):
            return False
        if p.cls == "defence":   # a defence missing a share of its turrets
            turrets = sum(1 for e in p.ents if e["item"] in TURRETS)
            return turrets and sum(1 for e in p.missing if e["item"] in TURRETS) >= max(1, LOST_TURRETS * turrets)
        made = {**inc["made"], "mw": inc["capacity_kw"] / 1000}
        return any(p.gain(i) >= REPAIR_SHARE * max(1.0, made.get(i, 0)) for i in p.gives if isinstance(p.gives[i], (int, float)))
    repairs = [n for n in queue if hurts(plans[n])]
    starved = inc["science"] < cfg["science_target"] * 0.5
    mode = "repair" if repairs else "iron-short" if "iron-plate" in short else "normal"
    iron, tap = world.depot["iron-plate"], depots["iron-plate"]["tap"]
    free = max(0, iron - reserve.get("iron-plate", 0))
    # ammunition: what the turrets lack against what the carrier already holds
    lack = sum(max(0, cfg["ammo_per_turret"] - world.turret_ammo.get(k, 0)) for k in world.turrets)
    carried = world.people["firearm-magazine"]
    ammo_need = max(0, lack - carried) * 4
    if carried >= max(lack, cfg["ammo_carrier_max"]):
        ammo = {"go": False, "iron-plate": 0, "why": f"the carrier holds {carried} magazines, the {len(world.turrets)} turrets lack {lack}"}
    else:
        floor = cfg["ammo_per_turret"] * 4   # physics: one turret's fill of magazines, 4 iron each
        ammo = {"go": True, "iron-plate": int(min(max(ammo_need, floor), max(floor, free))),
                "why": f"turrets lack {lack} magazines, {carried} carried"}
    # An assault takes a share of a minute's iron income (700 of 1,179/min when it was a fixed number).
    want = max(1, ASSAULT_SHARE * inc["made"]["iron-plate"])
    if mode == "repair":
        assault = {"go": False, "iron-plate": 0, "why": "repairs first: " + ", ".join(repairs)}
    elif free < want:
        assault = {"go": False, "iron-plate": 0,
                   "why": f"depots hold {iron} iron plates, {reserve.get('iron-plate', 0)} are held for {', '.join(heads) or 'the builders'}; an assault takes {want}"}
    elif starved and mode == "iron-short":
        assault = {"go": False, "iron-plate": 0, "why": f"science runs at {inc['science']:.0f}/min: iron goes to the mines first"}
    else:
        assault = {"go": True, "iron-plate": int(min(free, want * 1.5)), "why": f"{free} iron plates free above the builders' reserve"}
    shares = cfg["shares"] if mode == "normal" else {"builders": 1.0, "assault": 0.0, "ammo": 0.0}
    return {"time": int(time.time()), "tick": world.tick, "valid_s": 300, "mode": mode,
            "why": {"short": short, "repairs": repairs, "science": round(inc["science"], 1)},
            "depot": {i: world.depot[i] for i in ("iron-plate", "copper-plate", "steel-plate", "stone-brick", "stone",
                                                  "iron-gear-wheel", "electronic-circuit", "inserter", "transport-belt")},
            "income": {"iron-plate": round(inc["made"]["iron-plate"]), "copper-plate": round(inc["made"]["copper-plate"]),
                       "builders_tap": tap, "rows": inc["demand"]},
            "head": heads, "reserve": reserve, "shares": shares,
            "builders": builder_supply(world, graph, plans, queue),
            "allow": {"builders": {"go": True, "iron-plate": iron, "why": "the queue, top down"},
                      "assault": assault, "ammo": ammo}}


def allowance(who, item="iron-plate"):
    """For other tools: (go, count, why) from runtime/budget.json; everything is allowed when
    the file is missing or older than its `valid_s`."""
    try:
        b = json.loads(BUDGET.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True, None, "no budget file"
    if time.time() - b.get("time", 0) > b.get("valid_s", 300):
        return True, None, "budget file is stale"
    a = b.get("allow", {}).get(who, {})
    return bool(a.get("go", True)), a.get(item), a.get("why", "")


def reserved():
    """For other tools: {item: count} the builders' next plans hold in the depots."""
    try:
        b = json.loads(BUDGET.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return b.get("reserve", {}) if time.time() - b.get("time", 0) <= b.get("valid_s", 300) else {}


# --- reports --------------------------------------------------------------------------------

def bottleneck(world, graph, plans, order, inc):
    lines = []
    m, d, cfg = inc["made"], inc["demand"], graph["budget"]
    tap = graph["depots"]["iron-plate"]["tap"]
    todo = [plans[n] for n in order if plans[n].missing]
    iron_bill, copper_bill = sum(p.iron for p in todo), sum(p.copper for p in todo)
    short = binding(world, graph, plans, inc)
    lines.append(f"iron plates {inc['measured']['iron-plate']:.0f}/min now (ore {m['iron-ore']:.0f}; what stands could make {inc['design'].get('iron-plate', 0):.0f}); "
                 f"rows want {d.get('iron-plate', 0):.0f} (science {cfg['science_target']}/min = {cfg['science_target'] * cfg['science_iron']:.0f}), "
                 f"the builders' chests at the head of the lane take the first {tap}")
    lines.append(f"copper plates {inc['measured']['copper-plate']:.0f}/min now (could make {inc['design'].get('copper-plate', 0):.0f}), rows want "
                 f"{d.get('copper-plate', 0):.0f}; depots hold {world.depot['copper-plate']} copper, {world.depot['iron-plate']} iron")
    lines.append(f"drills: {inc['drills']}; furnaces: {inc['furnaces']}")
    starved = sorted({r for (r, st), n in inc["rows"].items() if st == "starved" and n >= inc["rows"].get((r, "ok"), 0)})
    lines.append(f"science {inc['science']:.1f}/min of {inc['science_target']} (red {inc['packs_used']['automation-science-pack']:.0f}, "
                 f"green {inc['packs_used']['logistic-science-pack']:.0f} used a minute); labs {inc['labs']}"
                 + (f"; rows without ingredients: {', '.join(starved)}" if starved else ""))
    surplus = m["iron-plate"] - d.get("iron-plate", 0)
    lines.append(f"queued and unbuilt: {sum(len(p.missing) for p in todo)} entities = {iron_bill:.0f} iron, {copper_bill:.0f} copper; "
                 f"iron left after the rows at full science: {surplus:.0f}/min"
                 + (f" -> the queue is paid in {iron_bill / surplus:.0f} min" if surplus > 0 else " -> every plate the builders take is a plate science does not get"))
    goal = needed_techs(world, graph["goal"])
    left = [t for t in goal if not world.tech[t]["done"]]
    units = sum(world.tech[t]["units"] * world.tech[t]["seconds"] for t in left if not world.tech[t]["trigger"]) / 60
    n_labs = sum(inc["labs"].values()) or 1
    lines.append(f"research to the rocket: {len(left)} technologies, {units:.0f} lab-minutes = {units / n_labs / 60:.1f} h with the {n_labs} labs "
                 f"when every pack is there (now {inc['labs'].get('working', 0)} labs work)")
    gates = [t for t in left if world.tech[t]["trigger"] and all(world.tech[r]["done"] for r in world.tech[t]["requires"])]
    best = None
    for p in plans.values():
        g = p.gain("iron-plate")
        if p.missing and g > 0 and not p.locked and (best is None or (p.iron + p.copper) / g < best[1]):
            best = (p, (p.iron + p.copper) / g, g)
    if "iron-plate" in short:
        lines.append(f"BOTTLENECK: iron plates ({short['iron-plate']})")
        if best:
            p, pb, g = best
            lines.append(f"ACTION: build {p.name}: +{g:.0f} iron plates/min for {p.iron:.0f} iron ({len(p.missing)} entities), pays back in {pb:.1f} min")
        else:
            lines.append("ACTION: no unbuilt plan adds iron: the next iron is a new patch (docs/mining.md: east, 3.1 M ore)")
    elif inc["science"] < 0.7 * inc["science_target"] and starved:
        lines.append(f"BOTTLENECK: science runs at {inc['science']:.0f} of {inc['science_target']}/min: rows without ingredients ({', '.join(starved)}) "
                     f"while iron is {inc['measured']['iron-plate']:.0f}/min. If iron only just came back this passes by itself; "
                     f"if it stays, the builders' tap ({tap}/min) plus the upstream rows leave the later rows dry")
        lines.append("ACTION: keep the builders from spending for a few minutes (the head chests fill at 2400 and the lane runs through), "
                     "or look at the starved row with bin/doctor")
    elif gates:
        for t in gates:
            p = next((q for q in plans.values() if q.gives.get("trigger") == t), None)
            if not p:
                lines.append(f"BOTTLENECK: trigger technology {t}: no plan sets it off")
                continue
            chain = [n for n in order if n == p.name or (plans[n].missing and any(
                isinstance(v, (int, float)) and p.raw.get(i, 0) > world.depot[i] for i, v in plans[n].gives.items()))]
            lines.append(f"BOTTLENECK: research gate {t} (trigger): {p.name} sets it off and stands {p.total - len(p.missing)}/{p.total}; "
                         f"it needs " + ", ".join(f"{n:.0f} {i}" for i, n in p.raw.items() if i in ("steel-plate", "stone-brick") and n) +
                         f" (depots: {world.depot['steel-plate']} steel)")
            lines.append("ACTION: build " + " -> ".join(chain) + f" next ({sum(plans[n].iron for n in chain):.0f} iron); "
                         "every technology behind the gate waits for it")
    else:
        lines.append(f"BOTTLENECK: lab time ({units / n_labs / 60:.1f} h): more packs a minute or more labs")
        if best:
            lines.append(f"ACTION: best payback: {best[0].name} (+{best[2]:.0f} iron/min, {best[1]:.1f} min)")
    return lines


def show_sim(events, trace, end, minutes):
    for when, kind, name, note in events:
        print(f"  {when:3d} min  {kind:5} {name:24} {note}")
    print("  minute  iron-in-depot  copper  steel  iron/min  science/min  building / waiting")
    for row in trace:
        if row["minute"] % 5 == 0 or row["minute"] == 1:
            what = f"{row['built'][0]} +{row['built'][1]}" if row["built"] else ("waits: " + ": ".join(row["waiting"]) if row["waiting"] else "idle")
            print(f"  {row['minute']:6d}  {row['iron']:13.0f}  {row['copper']:6.0f}  {row['steel']:5.0f}  {row['made_iron']:8.0f}  {row['science']:11.1f}  {what}")
    if end["left"]:
        print(f"  not paid within {minutes} min: " + ", ".join(f"{n} ({k} left)" for n, k in end["left"].items()))
    print(f"  research left to the rocket: {end['research_left']:.0f} units in {end['techs_left']} technologies")


def supply_line(sup):
    line = (f"builders' iron: {sup['stock']} in the depots + {sup['tap']}/min from their taps = {sup['have_hour']} an hour; "
            f"the wanted plans take {sup['need_hour']}" + (" -> SHORT: the plans that fill the depots are raised" if sup["short"] else ""))
    for name, st in sup["stranded"].items():
        line += (f"\n  {name}: {st['chests']} depot chests hold {st['iron']} iron (+{st['per_min']}/min) but are not in "
                 "config/depots.json: the builders cannot use them")
    return line


def main():
    args = sys.argv[1:]
    flags = {a for a in args if a.startswith("--")}
    words = [a for a in args if not a.startswith("--")]
    cmd = words[0] if words else "status"
    if cmd not in ("status", "queue", "sim", "budget", "bottleneck", "weights"):
        sys.exit(__doc__)
    world, graph, plans = load()
    inc = income(world, graph, plans)
    a = assess(world, graph, plans, inc)
    order, reasons, later = a["order"], a["reasons"], a["later"]
    age = int(time.time()) - world.synced
    if age > 120:
        print(f"warning: runtime/world.db is {age} s old (is the director running?)", file=sys.stderr)
    if cmd in ("queue", "weights"):
        print(supply_line(a["supply"]))
        for name, why in a["idle"].items():
            print(f"  IDLE {name}: stands, but {why}")
        if cmd == "weights":
            alloc = allocate(plans, a["weights"], dict(world.depot), world.raw)
            print(f"{'weight':>6} {'tier':8} {'plan':24} {'gets now':34} reason")
            for name in sorted(a["weights"], key=lambda n: -a["weights"][n]):
                got = alloc["plans"].get(name, {})
                gets = ", ".join(f"{k} {i.replace('-plate', '')}" for i, k in sorted(got.items(), key=lambda kv: -kv[1])[:2]) or "-"
                gets += f" [{alloc['builders'][name]} builders]" if name in alloc["builders"] else ""
                print(f"{a['weights'][name]:6.3f} {a['tiers'][name]:8} {name:24} {gets:34} {reasons[name]}")
            print()
            for name, why in later.items():
                if why.startswith("held"):
                    print(f" - {name:24} {why}")
            return
        for i, name in enumerate(order, 1):
            w = a["weights"].get(name)
            print(f"{i:2d} {name:24} {'' if w is None else f'w={w:.3f} '}{reasons[name]}")
        print()
        for name, why in later.items():
            print(f" - {name:24} {why}")
        unknown = [n for n in plans if not plans[n].known]
        if unknown:
            print("\nnot in config/plan-graph.json (class guessed from the name): " + ", ".join(unknown))
        # The operator's pins and what defence forced apply here as they do in the director.
        from . import autopilot
        forced, dropped = autopilot._forced()
        pins = autopilot.read_pins()
        merged = autopilot.merge(order, pins, [n for n in forced if n in plans and plans[n].missing], list(dropped), set(plans),
                                 urgent=a["urgent"])
        if merged != order:
            print("\nwith config/queue-pins.json and the forced plans applied:")
        order = merged
        text = json.dumps(order, ensure_ascii=False)
        print("\n" + text)
        if pins.get("manual"):
            print("config/queue-pins.json says manual: the director does not write the queue")
        if "--write" in flags:
            from .paths import write_atomic
            write_atomic(QUEUE, text + "\n")
            print(f"written to {QUEUE}")
    elif cmd == "sim":
        minutes = 60
        for a in args:
            if a.startswith("--minutes="):
                minutes = int(a.split("=")[1])
        grant = Counter()
        for w in words[1:]:
            if "=" in w:
                grant[w.split("=")[0]] += int(w.split("=")[1])
        if "--current" in flags:
            order = [n for n in json.loads(QUEUE.read_text(encoding="utf-8")) if n in plans]
        else:  # plans that wait for research join the queue when it is done
            order = propose(world, graph, plans, inc, all_tech=True)[0]
        print(("current queue" if "--current" in flags else "proposed queue") + (", foreman never passes" if "--strict" in flags else "")
              + (f", granted {dict(grant)}" if grant else "") + f", {minutes} min:")
        show_sim(*simulate(world, graph, plans, order, minutes, "--strict" in flags, grant, inc), minutes)
    elif cmd == "budget":
        b = budget(world, graph, plans, inc)
        text = json.dumps(b, ensure_ascii=False, indent=1)
        print(text)
        if "--dry" not in flags:
            BUDGET.write_text(text + "\n", encoding="utf-8")
    elif cmd == "bottleneck":
        print("\n".join(bottleneck(world, graph, plans, order, inc)))
    else:
        design = sum(p.kw - p.kw_missing for p in plans.values())
        print(f"tick {world.tick}, evolution {inc['evolution']:.3f}, power {inc['power_kw'] / 1000:.1f} of {inc['capacity_kw'] / 1000:.1f} MW "
              f"(standing machines {design / 1000:.1f} MW at design)")
        print("\n".join(bottleneck(world, graph, plans, order, inc)))
        print()
        for i, name in enumerate(order, 1):
            print(f"{i:2d} {name:24} {reasons[name]}")
        print(f"\n{len(later)} plans left out (bin/schedule queue lists why)")
