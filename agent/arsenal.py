"""Arsenal: a human wave of hand-crafting workers keeps the armoury chests stocked.

  bin/arsenal run               the supervisor (tmux window `arsenal`); resumes from runtime/arsenal.json
  bin/arsenal status            orders, stock, ETA, crew, server health
  bin/arsenal order ITEM N      set the target for ITEM (0 closes the order); the supervisor reads
                                config/arsenal.json again on every pass
  bin/arsenal where ITEM        the armoury chests that hold ITEM: x y count (for `take`)
  bin/arsenal site              where the armoury block goes (free ground, on no plan's footprint)
  bin/arsenal plan [--write]    the block as a plan file (plans/arsenal.json) so lint and tidy know it
  bin/arsenal stop              send every crafter home and end the supervisor

Crafters are script-driven characters (lua/modules/crew.lua). A trip: walk to depot chests, take
plates (never below the floor of config/arsenal.json, never from a bus lane), hand-craft with
the intermediate steps (the game queues gears and cables itself), store the result in the
armoury chest of that item. The armoury is a strip of iron chests the crafters craft and place
themselves, with rows of standing spots on both sides. Nothing is spawned but the workers.
Docs: docs/arsenal.md.
"""
import json
import math
import os
import re
import sys
import time

from .paths import ROOT, RUNTIME, write_atomic

CONFIG = ROOT / "config" / "arsenal.json"
STATE = RUNTIME / "arsenal.json"
LOG = RUNTIME / "logs" / "arsenal.log"
DEPOTS = ROOT / "config" / "depots.json"
PLANS = ROOT / "plans"
PLAN_NAME = "arsenal"

DEFAULTS = {
    "orders": {
        "submachine-gun": {"target": 600},
        "firearm-magazine": {"target": 60000},
        "piercing-rounds-magazine": {"target": 10000, "weight": 0.5},
        "gun-turret": {"target": 400},
        "repair-pack": {"target": 2000, "weight": 0.5},
    },
    # What the depots keep for the builders: an item is only taken above its floor.
    "floors": {"iron-plate": 3000, "copper-plate": 400, "steel-plate": 300, "stone-brick": 500, "default": 100},
    # Extra chests set aside for the arsenal ([{chest: [x, y], stand: [x, y]}]); floors count them too.
    "sources": [],
    "crew": {"start": 50, "max": 320, "trip_seconds": 180, "idle_seconds": 45, "spawn_per_pass": 12},
    "health": {"ups": 57.0, "rtt": 0.3, "seconds": 20},
    "block": None,                    # {"x": tile, "y": tile}: set by `site` on the first run
    "cols": 40, "rows": 4,            # chest columns; rows of standing spots on each side
    "chest": "iron-chest", "chest_slots": 32,
    "near": [0, -10],                 # the block is sought near this point (the depot rows)
    "pass_seconds": 5,
    # Suits for the turret assault squad (agent/assault.py MAX_SQUAD workers): the best armour that
    # can be made by hand now, and for a gridded one its shields and generators (assault.suit_layout).
    # These orders come on their own as research allows; an entry under "orders" for the same item wins.
    "suits": 4,
    # The provide order: crafters carry armoury stock into the logistic chests (storage or passive
    # provider) nearest the armoury, so robots can take it, until the network holds items[item].
    # per_hour bounds what a sink (ghosts nobody wants) can draw: at most per_hour x target an hour.
    "provide": {"items": {}, "radius": 40, "per_hour": 3.0, "every": 60},
}
# What the crafters take from the depots as it is. advanced-circuit is a machine product the
# depots hold by the thousand: modular armour and every shield take it, hand-made it would need
# 6 s each and plastic (2026-12-20).
RAW = {"iron-plate", "copper-plate", "steel-plate", "stone-brick", "stone", "wood", "coal", "plastic-bar",
       "advanced-circuit"}
SUIT_ARMOURS = ["power-armor-mk2", "power-armor", "modular-armor", "heavy-armor"]           # best first
SUIT_SHIELDS = ["energy-shield-mk2-equipment", "energy-shield-equipment"]
SUIT_GENERATORS = ["fission-reactor-equipment", "solar-panel-equipment"]
SUIT_ITEMS = SUIT_ARMOURS + SUIT_SHIELDS + SUIT_GENERATORS
MARGIN = 3              # free tiles left and right of the chest strip
REACH = 8.5             # a crafter stores from this far at most (the game allows 10)
SLOTS_RAW, SLOTS_OUT = 40, 30   # stacks of materials and of products a crafter carries at most
BATCH = 12              # chests one crafter places in a trip
BAD_RETRY = 1800        # seconds before a chest spot that could not be placed is tried again: what
                        # blocks it is nearly always passing (a worker, litter), never the ground itself
FREE = "free"           # the item of a chest spot no order needs now: the next order short of chests takes it
WAIT = 1200             # ticks a crafter waits at the end of a trip: without a supervisor it goes
                        # idle after that and the director sends it home
MAX_ERRORS = 3

# Japanese given names (never numbers or role words), apart from every other tool's.
A = ["うめ", "まつ", "たけ", "きく", "つる", "かめ", "とら", "くま", "うし", "いね", "こめ", "はな", "ふじ", "すぎ",
     "くり", "かき", "さと", "しま", "はま", "やま", "かわ", "たに", "もり", "いわ", "いし", "たま",
     "あさ", "ゆう", "なか", "みね", "せき", "おか", "くに", "とみ", "まさ", "やす", "かね", "とく"]
B = ["きち", "ぞう", "じ", "すけ", "た", "お", "へい", "ごろう", "のすけ", "じろう", "たろう", "え", "よ", "の",
     "ひこ", "さぶろう", "しろう", "いち", "まる", "べえ", "えもん", "さく", "ま", "と"]


def own_names():
    return [a + b for b in B for a in A]


def names(count, taken=()):
    """`count` given names of ours that nobody in `taken` carries."""
    taken, out = set(taken), []
    for n in own_names():
        if n not in taken:
            out.append(n)
            taken.add(n)
            if len(out) == count:
                return out
    return out


def foreign_names():
    """Names the other tools use (their lists, the roster)."""
    taken = set()
    try:
        from . import assault, build, explore, quartermaster
        try:
            from . import garrison
            taken |= {a + b for a in garrison.A for b in garrison.B}
        except (ImportError, AttributeError):
            pass
        taken |= set(build.NAMES) | set(build.HELPERS) | set(quartermaster.HAULERS)
        taken |= set(assault.NAMES) | set(assault.WAVE_NAMES)
        taken |= {a + b for a in explore.A for b in explore.B}
        taken |= set(json.loads((ROOT / "config" / "roster.json").read_text(encoding="utf-8")))
    except (ImportError, OSError, ValueError, AttributeError):
        pass
    return taken


def log(text):
    line = f"{time.strftime('%H:%M:%S')} {text}"
    print(line, flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


# --- config and state -----------------------------------------------------------------------

def merged(base, over):
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = merged(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) and k != "orders" else v
    return out


def load_config(path=None):
    path = path or CONFIG
    try:
        return merged(DEFAULTS, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return merged(DEFAULTS, {})


def save_config(cfg, path=None):
    write_atomic(path or CONFIG, json.dumps(cfg, ensure_ascii=False, indent=1) + "\n")


def new_state():
    return {"chests": [], "crew": {}, "cap": None, "curve": [], "history": [], "taken": {}, "recipes": {},
            "stock": {}, "depot": {}, "health": {}, "milestones": {}, "notes": {}, "made": {}, "mine": [],
            "provide": {}, "provided": []}


def load_state(path=None):
    try:
        return merged(new_state(), json.loads((path or STATE).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return new_state()


def save_state(state, path=None):
    write_atomic(path or STATE, json.dumps(state, ensure_ascii=False, indent=1) + "\n")


def alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


# --- recipes --------------------------------------------------------------------------------

def expand(recipes, item, count=1.0, _depth=0):
    """What `count` of `item` costs a hand-crafter: ({raw item: amount}, seconds), through every
    intermediate it can make by hand. None when the item cannot be made by hand now."""
    r = recipes.get(item)
    if not r or not r.get("enabled") or not r.get("hand") or _depth > 8:
        return None
    crafts = count / (r.get("yield") or 1)
    raw, seconds = {}, crafts * r["seconds"]
    for name, amount in r["ingredients"].items():
        need = amount * crafts
        sub = None if name in RAW else expand(recipes, name, need, _depth + 1)
        if sub is None:
            if name not in RAW and name not in recipes:
                return None           # an ingredient we know nothing about (a fluid, a machine product)
            if name not in RAW and not (recipes[name].get("enabled") and recipes[name].get("hand")):
                return None
            raw[name] = raw.get(name, 0) + need
        else:
            for k, v in sub[0].items():
                raw[k] = raw.get(k, 0) + v
            seconds += sub[1]
    return raw, seconds


def stack(recipes, item):
    return (recipes.get(item) or {}).get("stack") or {"iron-plate": 100, "copper-plate": 100, "steel-plate": 100,
                                                       "stone-brick": 100, "stone": 50, "wood": 100, "coal": 50}.get(item, 50)


def carry_limit(recipes, item, raw):
    """Units of `item` one crafter carries the materials and the products for."""
    best = 10 ** 9
    per_slot = stack(recipes, item) * SLOTS_OUT
    best = min(best, per_slot)
    total = sum(v / stack(recipes, k) for k, v in raw.items())     # stacks per unit
    if total > 0:
        best = min(best, int(SLOTS_RAW / total))
    return max(1, best)


# --- the block ------------------------------------------------------------------------------

class Block:
    """The armoury: two rows of chests, `rows` rows of standing spots north and south of them.
    (x, y) is the north-west tile; the block is cols + 2 * MARGIN wide, 4 * rows + 4 tall."""

    def __init__(self, x, y, cols=40, rows=4):
        self.x, self.y, self.cols, self.rows = int(x), int(y), int(cols), int(rows)
        self.w, self.h = self.cols + 2 * MARGIN, 4 * self.rows + 4
        self.north = self.y + 2 * self.rows + 1        # tile row of the north chests
        self.south = self.north + 1

    def tiles(self):
        return {(x, y) for x in range(self.x, self.x + self.w) for y in range(self.y, self.y + self.h)}

    def chest(self, i):
        """Centre of chest i: columns west to east, north then south in each."""
        col, side = divmod(i, 2)
        return [self.x + MARGIN + col + 0.5, (self.south if side else self.north) + 0.5]

    def capacity(self):
        return 2 * self.cols

    def door(self, chest):
        """Where one stands right in front of a chest (the row next to the strip stays free)."""
        north = chest[1] < self.south
        return [chest[0], chest[1] - 1 if north else chest[1] + 1]

    def slots(self):
        """Every standing spot, centres: rows two tiles apart, a spot on every tile of a row."""
        out = []
        for k in range(1, self.rows + 1):
            for c in range(self.cols):
                x = self.x + MARGIN + c + 0.5
                out.append([x, self.north - 2 * k + 0.5])
                out.append([x, self.south + 2 * k + 0.5])
        return out

    def gate(self):
        """Where new crafters appear: the middle of the north edge."""
        return [self.x + self.w / 2, self.y + 0.5]


def find_site(blocked, near, w, h, span=140):
    """North-west tile of the free w x h rectangle nearest to `near`, or None. `blocked` is a set
    of tiles (buildings, water, ore, every plan's footprint)."""
    best, best_d = None, None
    nx, ny = near
    for x in range(int(nx) - span, int(nx) + span - w):
        for y in range(int(ny) - span, int(ny) + span - h):
            d = (x + w / 2 - nx) ** 2 + (y + h / 2 - ny) ** 2
            if best_d is not None and d >= best_d:
                continue
            if all((tx, ty) not in blocked for tx in range(x, x + w) for ty in (y, y + h - 1)) and \
                    all((tx, ty) not in blocked for tx in range(x, x + w) for ty in range(y, y + h)):
                best, best_d = (x, y), d
    return best


def ground(skip=(PLAN_NAME,)):
    """Tiles nothing may be put on: what stands (runtime/world.db), water, ore, every plan."""
    from . import world
    from .oil import footprint
    w = world.World()
    blocked = set(w.solid) | set(w.water) | set(w.ore)
    w.db.close()
    for path in sorted(PLANS.glob("*.json")):
        if path.stem in skip:
            continue
        try:
            for e in json.loads(path.read_text(encoding="utf-8")).get("entities", []):
                blocked.update(footprint(e))
        except (ValueError, KeyError):
            continue
    return blocked


def block_of(cfg):
    b = cfg.get("block")
    return Block(b["x"], b["y"], cfg["cols"], cfg["rows"]) if b else None


def plan_json(cfg):
    block = block_of(cfg)
    ents = [{"item": cfg["chest"], "x": block.chest(i)[0], "y": block.chest(i)[1]} for i in range(block.capacity())]
    return {"name": PLAN_NAME,
            "description": "The armoury (agent/arsenal.py): chests the hand-crafters place and fill; never queued. "
                           f"Ground kept free around it: {block.x},{block.y} to {block.x + block.w},{block.y + block.h}.",
            "entities": ents}


# --- planning a pass (pure) -----------------------------------------------------------------

def trip_done(trip, worker):
    """Commands of the trip the worker has finished."""
    left = worker.get("queued", 0) + (1 if worker.get("doing") else 0)
    return len(trip["cmds"]) - left


def trip_over(trip, worker):
    """The trip ended: it is in its last wait, idle, or stopped on an error."""
    if worker.get("error"):
        return True
    if not worker.get("queued"):
        return not worker.get("doing") or worker.get("doing") == "wait"
    return False


def takes_pending(trip, worker):
    return trip_done(trip, worker) < trip.get("take_end", 0)


def reserved(crew, workers):
    """{(chest x, chest y, item): n} that crafters on their way will still take."""
    out = {}
    for name, c in crew.items():
        trip, w = c.get("trip"), workers.get(name)
        if trip and w and not trip_over(trip, w) and takes_pending(trip, w):
            for x, y, item, n in trip.get("takes", []):
                out[(x, y, item)] = out.get((x, y, item), 0) + n
    return out


def inflight(crew, workers):
    """({item: units being made}, {(chest x, chest y): units on their way to it})."""
    items, chests = {}, {}
    for name, c in crew.items():
        trip, w = c.get("trip"), workers.get(name)
        if trip and w and trip.get("kind") == "make" and not trip_over(trip, w):
            items[trip["item"]] = items.get(trip["item"], 0) + trip["units"]
            key = tuple(trip["chest"])
            chests[key] = chests.get(key, 0) + trip["units"]
    return items, chests


def available(sources, floors, held):
    """{item: n} the crafters may take now: the depots' total less the floor and what is on order.
    `sources` is [{chest, stand, contents}], `held` the output of reserved()."""
    total = {}
    for s in sources:
        for item, n in s["contents"].items():
            total[item] = total.get(item, 0) + n
    out = {}
    for item, n in total.items():
        floor = floors.get(item, floors.get("default", 0))
        out[item] = max(0, n - floor - sum(v for (x, y, i), v in held.items() if i == item))
    return out


def allocate(sources, held, item, need, home):
    """Chests to take `need` of `item` from: [[x, y, item, n, stand]]. One chest that holds it all
    and is nearest to `home` if there is one, else the fullest chests first."""
    cands = []
    for s in sources:
        x, y = s["chest"]
        free = s["contents"].get(item, 0) - held.get((x, y, item), 0)
        if free > 0:
            cands.append((free, s))
    whole = [(math.dist(s["chest"], home), free, s) for free, s in cands if free >= need]
    if whole:
        _, _, s = min(whole, key=lambda t: t[0])
        return [[s["chest"][0], s["chest"][1], item, need, s["stand"]]]
    out, left = [], need
    for free, s in sorted(cands, key=lambda t: -t[0]):
        n = min(free, left)
        out.append([s["chest"][0], s["chest"][1], item, n, s["stand"]])
        left -= n
        if left <= 0 or len(out) >= 4:
            break
    return out


def walk_takes(takes):
    """Walk and take commands for allocate()'s output, one walk per stand."""
    cmds, at = [], None
    for x, y, item, n, stand in takes:
        if stand != at:
            at = stand
            cmds.append({"type": "walk", "x": stand[0], "y": stand[1], "radius": 2})
        cmds.append({"type": "take", "x": x, "y": y, "item": item, "count": int(n)})
    return cmds


def pick_slot(slots, used, chest, own=None):
    """The free standing spot nearest to the chest (the crafter's own spot counts as free)."""
    best, best_d = None, None
    for s in slots:
        if tuple(s) in used and (own is None or tuple(s) != tuple(own)):
            continue
        d = math.dist(s, chest)
        if best_d is None or d < best_d:
            best, best_d = s, d
    return best


def deliveries(block, chests, carried, skip=()):
    """Walk and store commands for the products a crafter carries besides the trip's own."""
    cmds = []
    for item in sorted(carried):
        if item in skip:
            continue
        home = next((c for c in chests if c["item"] == item and c.get("placed")), None)
        if home:
            door = block.door([home["x"], home["y"]])
            cmds.append({"type": "walk", "x": door[0], "y": door[1], "radius": 2.5})
            cmds.append({"type": "store", "x": home["x"], "y": home["y"], "item": item, "skip": True})
    return cmds


def make_trip(block, item, units, takes, chest, slot, extra=(), crafts=None):
    """One crafting trip. Near the chest the crafting runs on the walk home and the crafter stores
    from its spot; from a spot out of reach it crafts there and walks to the chest's door."""
    cmds = walk_takes(takes)
    take_end = len(cmds)
    crafts = int(crafts or units)       # a recipe that gives two a time is asked for half as often
    near = math.dist(slot, chest) <= REACH
    if near:
        cmds.append({"type": "craft", "recipe": item, "count": crafts, "bg": True})
        cmds.append({"type": "walk", "x": slot[0], "y": slot[1], "radius": 0.7})
    else:
        door = block.door(chest)
        cmds.append({"type": "walk", "x": slot[0], "y": slot[1], "radius": 0.7})
        cmds.append({"type": "craft", "recipe": item, "count": crafts})
        cmds.append({"type": "walk", "x": door[0], "y": door[1], "radius": 2.5})
    cmds.append({"type": "store", "x": chest[0], "y": chest[1], "item": item, "skip": True})
    cmds += list(extra)
    cmds.append({"type": "wait", "ticks": WAIT})
    return {"kind": "make", "item": item, "units": int(units), "chest": list(chest), "slot": list(slot),
            "takes": [t[:4] for t in takes], "take_end": take_end, "cmds": cmds, "near": near}


def build_trip(block, chest_item, spots, takes, extra=()):
    """Craft the chests and place them, each from its door."""
    cmds = walk_takes(takes)
    take_end = len(cmds)
    cmds.append({"type": "craft", "recipe": chest_item, "count": len(spots)})
    for x, y in spots:
        door = block.door([x, y])
        # a tight radius: a crafter that stops on the chest's own tile blocks the place
        cmds.append({"type": "walk", "x": door[0], "y": door[1], "radius": 0.4})
        cmds.append({"type": "place", "item": chest_item, "x": x, "y": y})
    cmds += list(extra)
    cmds.append({"type": "wait", "ticks": WAIT})
    return {"kind": "build", "spots": [list(s) for s in spots], "takes": [t[:4] for t in takes],
            "take_end": take_end, "cmds": cmds}


def home_trip(block, chests, carried, spare):
    """Hand everything in and leave: products to their chests, the rest to the spare chest."""
    cmds = deliveries(block, chests, carried)
    if spare and carried:
        door = block.door([spare["x"], spare["y"]])
        cmds.append({"type": "walk", "x": door[0], "y": door[1], "radius": 2.5})
        cmds.append({"type": "store", "x": spare["x"], "y": spare["y"], "skip": True})
    cmds.append({"type": "leave"})
    return {"kind": "home", "cmds": cmds, "takes": [], "take_end": 0}


# --- the provide order: armoury stock into the logistic network ------------------------------

def provide_inflight(crew, workers, before=None):
    """{item: units} on their way to a logistic chest (provide trips not over; with `before`, only
    trips handed out before that time)."""
    out = {}
    for name, c in crew.items():
        trip, w = c.get("trip"), workers.get(name)
        if before is not None and (trip or {}).get("t", 0) >= before:
            continue
        if trip and w and trip.get("kind") == "provide" and not trip_over(trip, w):
            out[trip["item"]] = out.get(trip["item"], 0) + trip["units"]
    return out


def provided_since(provided, since):
    """{item: units} handed out to provide trips since `since` ([[t, item, n], ...])."""
    out = {}
    for t, item, n in provided:
        if t >= since:
            out[item] = out.get(item, 0) + n
    return out


def provide_needs(pcfg, net, stock, flying, sent_hour, recipes=None):
    """{item: units} to carry now: the network's shortfall against the target, less what is on its
    way, bounded by the armoury's stock, one crafter's load and the hourly cap."""
    out = {}
    per_hour = float(pcfg.get("per_hour", 3.0))
    for item, target in (pcfg.get("items") or {}).items():
        target = int(target)
        short = target - int(net.get(item, 0)) - int(flying.get(item, 0))
        room = int(per_hour * target) - int(sent_hour.get(item, 0))
        n = min(short, int(stock.get(item, 0)), room, stack(recipes or {}, item) * SLOTS_OUT)
        if target > 0 and n > 0:
            out[item] = n
    return out


def provide_dest(chests, item, units, recipes=None, centre=(0, 0)):
    """The logistic chest nearest `centre` with room for `units` of `item`, or None."""
    need = math.ceil(units / stack(recipes or {}, item))
    fits = [c for c in chests if c.get("e", 0) >= need]
    return min(fits, key=lambda c: math.dist((c["x"], c["y"]), centre)) if fits else None


def provide_trip(item, units, takes, dest, extra=()):
    """Take from the armoury chests, walk to the logistic chest, store there."""
    cmds = walk_takes(takes)
    take_end = len(cmds)
    cmds.append({"type": "walk", "x": dest["x"], "y": dest["y"], "radius": 3})
    cmds.append({"type": "store", "x": dest["x"], "y": dest["y"], "item": item})
    cmds += list(extra)
    cmds.append({"type": "wait", "ticks": WAIT})
    # taken: the armoury is not a depot, so these takes never count as raw inflow
    return {"kind": "provide", "item": item, "units": int(units), "dest": [dest["x"], dest["y"]],
            "takes": [t[:4] for t in takes], "take_end": take_end, "cmds": cmds, "taken": True}


def suit_orders(cfg, recipes):
    """{item: {"target": n}} for cfg["suits"] suits: the best armour of SUIT_ARMOURS that can be made
    by hand now (researched, every ingredient a RAW item or hand-made), and when it has a grid
    (recipes[item]["grid"]) the best such shield and generator in the counts assault.suit_layout
    fits. Nothing when suits is 0."""
    n = int(cfg.get("suits") or 0)
    if n <= 0:
        return {}
    can = lambda i: i in recipes and expand(recipes, i) is not None   # noqa: E731
    armour = next((a for a in SUIT_ARMOURS if can(a)), None)
    if not armour:
        return {}
    out = {armour: {"target": n, "suit": True}}
    grid = recipes[armour].get("grid")
    shield = next((i for i in SUIT_SHIELDS if can(i) and recipes[i].get("shape")), None)
    gen = next((i for i in SUIT_GENERATORS if can(i) and recipes[i].get("shape")), None)
    if grid and shield and gen:
        from .assault import suit_layout
        k_s, k_g = suit_layout(grid, recipes[shield]["shape"], recipes[gen]["shape"])
        if k_s and k_g:
            out[shield] = {"target": n * k_s, "suit": True}
            out[gen] = {"target": n * k_g, "suit": True}
    return out


def all_orders(cfg, recipes):
    """The suit orders and config's orders (config's win for the same item)."""
    out = suit_orders(cfg, recipes)
    out.update(cfg["orders"])
    return out


def open_orders(cfg, recipes, stock, flying):
    """Orders that are researched, hand-craftable and short, least advanced first:
    [(item, target, have, raw per unit, seconds per unit)]."""
    out = []
    for item, o in all_orders(cfg, recipes).items():
        target = int(o.get("target", 0)) if isinstance(o, dict) else int(o)
        weight = float(o.get("weight", 1.0)) if isinstance(o, dict) else 1.0
        cost = expand(recipes, item)
        have = stock.get(item, 0) + flying.get(item, 0)
        if target <= 0 or cost is None or have >= target:
            continue
        out.append((have / target / max(weight, 0.01), item, target, have, cost[0], cost[1]))
    return [t[1:] for t in sorted(out)]


def units_for(cfg, recipes, item, target, have, raw, seconds, avail, carried, room):
    """Units one trip makes: bounded by the order, the trip time, the inventory, the chest's room
    and the plates the depots can spare. 0 when it is not worth a walk."""
    by_time = max(1, int(cfg["crew"]["trip_seconds"] / max(seconds, 0.01)))
    want = min(target - have, by_time, carry_limit(recipes, item, raw), room)
    funds = min(int((avail.get(k, 0) + carried.get(k, 0)) / v) for k, v in raw.items()) if raw else want
    units = min(want, funds)
    least = min(target - have, max(1, by_time // 4), max(1, room))
    return units if units >= least and units > 0 else 0


def chest_capacity(cfg, recipes, item):
    return cfg["chest_slots"] * stack(recipes, item)


def eta(target, have, seconds, raw, crew, inflow, avail):
    """(minutes, what limits) for an order: hand time over the crew, and each raw item over what
    the depots can spare now plus what flows in a minute."""
    left = max(0, target - have)
    if left == 0:
        return 0.0, "stocked"
    worst, why = left * seconds / 60 / max(crew, 1), f"hands ({crew} crafters)"
    for item, per in raw.items():
        need = left * per - avail.get(item, 0)
        if need <= 0:
            continue
        rate = inflow.get(item, 0)
        if rate <= 0:
            return None, f"{item} (none comes in; {need:.0f} short)"
        if need / rate > worst:
            worst, why = need / rate, f"{item} ({rate:.0f}/min comes in)"
    return worst, why


def inflow_rates(history, window=600):
    """Raw items a minute that arrive in the depots: the change of their stock plus what the
    crafters took, over the last `window` seconds of history [[t, depot, taken], ...]."""
    if len(history) < 2:
        return {}
    last = history[-1]
    first = next((h for h in history if last[0] - h[0] <= window), history[0])
    dt = last[0] - first[0]
    if dt < 30:
        return {}
    # Step by step, rises only: a depot that builders empty and its belt fills again (coal-depot
    # holds 400 at most and is back at 400 a minute after the builders took 300) shows no net
    # change over the window, but what came in is every rise between two readings.
    span = [h for h in history if h[0] >= first[0]]
    out = {}
    for a, b in zip(span, span[1:]):
        for item in set(a[1]) | set(b[1]) | set(a[2]) | set(b[2]):
            d = b[1].get(item, 0) - a[1].get(item, 0) + b[2].get(item, 0) - a[2].get(item, 0)
            out[item] = out.get(item, 0.0) + max(0.0, d)
    return {k: v * 60 / dt for k, v in out.items()}


def next_cap(cap, cfg, healthy, wanted, crew):
    """The crew limit after a health reading: doubled while the server is well and more hands
    are wanted than allowed, halved while it is not."""
    lo, hi = cfg["crew"]["start"], cfg["crew"]["max"]
    cap = cap or lo
    if not healthy:     # halved, never below 10 nor above crew.max (a max of 8 stays 8)
        return min(hi, max(10, min(cap, max(crew, 10)) // 2))
    if wanted > cap:
        return min(hi, cap * 2)
    return max(lo, min(cap, hi))


# --- the game -------------------------------------------------------------------------------

RECIPES_LUA = r'''
local f, out = game.forces.player, {}
local hand = prototypes.entity.character.crafting_categories
for _, n in ipairs(helpers.json_to_table([==[
%s]==])) do
  local r = f.recipes[n]
  if r then
    local ok, cats = pcall(function() return r.prototype.categories end)
    if not ok or not cats then cats = {r.prototype.category} end
    local by_hand = false
    for _, c in pairs(cats) do if hand[c] then by_hand = true end end
    local ing, y = {}, 1
    for _, i in pairs(r.ingredients) do ing[i.name] = i.amount; if i.type == "fluid" then by_hand = false end end
    for _, p in pairs(r.products) do if p.name == n then y = p.amount end end
    local it = prototypes.item[n]
    local g = it and it.equipment_grid
    local eq = it and it.place_as_equipment_result
    out[n] = {enabled = r.enabled, seconds = r.energy, hand = by_hand, ingredients = ing, yield = y,
              stack = it and it.stack_size or nil, grid = g and {g.width, g.height} or nil,
              shape = eq and {eq.shape.width, eq.shape.height} or nil}
  end
end
for _, n in ipairs({"iron-plate", "copper-plate", "steel-plate", "stone-brick", "stone", "wood", "coal"}) do
  out[n] = out[n] or {enabled = false, hand = false, seconds = 0, ingredients = {}, stack = prototypes.item[n].stack_size}
end
rcon.print(helpers.table_to_json({recipes = out, speed = 1 + f.manual_crafting_speed_modifier}))
'''

LOOK_LUA = r'''
local s, out = game.surfaces[1], {}
for i, p in ipairs(helpers.json_to_table([==[
%s]==])) do
  local e = s.find_entities_filtered{position = p, type = {"container", "logistic-container"}, limit = 1}[1]
  if e then
    local inv, c = e.get_inventory(defines.inventory.chest), {}
    for _, st in pairs(inv.get_contents()) do c[st.name] = (c[st.name] or 0) + st.count end
    out[i] = {n = e.name, c = c, e = inv.count_empty_stacks()}
  else
    out[i] = {}
  end
end
rcon.print(helpers.table_to_json({tick = game.tick, chests = out}))
'''

PROVIDE_LUA = r'''
local p = helpers.json_to_table([==[
%s]==])
local s, f = game.surfaces[1], game.forces.player
local c, R, out, best, bd = p.centre, p.radius, {chests = {}, net = {}}, nil, nil
for _, e in pairs(s.find_entities_filtered{area = {{c[1] - R, c[2] - R}, {c[1] + R, c[2] + R}},
                                          type = "logistic-container", force = f, limit = 200}) do
  local m = e.prototype.logistic_mode
  local n = e.logistic_network
  if n and (m == "storage" or m == "passive-provider") then
    local d = (e.position.x - c[1]) ^ 2 + (e.position.y - c[2]) ^ 2
    out.chests[#out.chests + 1] = {x = e.position.x, y = e.position.y, mode = m, id = n.network_id,
                                   e = e.get_inventory(defines.inventory.chest).count_empty_stacks()}
    if not bd or d < bd then best, bd = n, d end
  end
end
if best then
  out.id = best.network_id
  for _, it in ipairs(p.items) do out.net[it] = best.get_item_count(it) end
end
rcon.print(helpers.table_to_json(out))
'''

INTERMEDIATES = ["iron-gear-wheel", "copper-cable", "electronic-circuit", "pipe", "iron-stick", "firearm-magazine",
                 "iron-chest", "wooden-chest"]


def read_recipes(items):
    """Recipes of the ordered items and of what they are made of (a few lookups by name)."""
    from . import rcon
    known, todo = {}, list(dict.fromkeys(list(items) + INTERMEDIATES))
    for _ in range(4):
        got = json.loads(rcon.lua(RECIPES_LUA % json.dumps(todo)))
        speed = got.get("speed") or 1
        for name, r in (got.get("recipes") or {}).items():
            r["ingredients"] = r.get("ingredients") if isinstance(r.get("ingredients"), dict) else {}
            r["seconds"] = (r.get("seconds") or 0) / speed
            known[name] = r
        todo = [i for r in known.values() for i in r["ingredients"] if i not in known and i not in RAW]
        if not todo:
            break
    return known


def look(points):
    """Contents of the chests at `points` (one lookup by position each) and the game tick."""
    from . import rcon
    if not points:
        return {"tick": int(rcon.lua("rcon.print(game.tick)").strip()), "chests": []}
    got = json.loads(rcon.lua(LOOK_LUA % json.dumps([list(p) for p in points])))
    chests = got.get("chests") if isinstance(got.get("chests"), list) else []
    for c in chests:
        if not isinstance(c.get("c"), dict):
            c["c"] = {}
    return {"tick": got["tick"], "chests": chests}


def provide_look(centre, radius, items):
    """Logistic chests (storage, passive provider) within `radius` of `centre`, and the counts of
    `items` in the network of the nearest: {"chests": [...], "net": {item: n}, "id": n}."""
    from . import rcon
    got = json.loads(rcon.lua(PROVIDE_LUA % json.dumps({"centre": list(centre), "radius": radius, "items": list(items)})))
    got["chests"] = [c for c in got.get("chests") or [] if isinstance(c, dict) and c.get("id") == got.get("id")] \
        if isinstance(got.get("chests"), list) else []
    got["net"] = got.get("net") if isinstance(got.get("net"), dict) else {}
    return got


def spawn_with(name, at, cmds):
    """Spawn and order in one command, so the director never sees the crafter idle."""
    from . import crew, rcon
    return rcon.lua(
        f'local ok = remote.call("claude", "call", "crew", "spawn", "{name}", {at[0]}, {at[1]}) '
        f'rcon.print(ok .. " " .. remote.call("claude", "call", "crew", "order", "{name}", '
        f'{crew._lua_value(cmds)}, false, false))').strip()


class Health:
    """UPS (game ticks over wall-clock seconds, a window of 20 s or more) and the RCON round trip.
    `ok` is the last reading (no new crafters while it is false); `sick` means it has been bad for
    the whole window (the crew limit is halved): one autosave hiccup does not cut the crew."""

    def __init__(self, cfg):
        self.cfg, self.samples, self.ups, self.rtt, self.ok = cfg, [], None, None, True
        self.bad_since = None
        self.sick = False

    def read(self, tick, rtt, now=None):
        now = now or time.time()
        self.samples.append((now, tick))
        self.rtt = rtt
        span = self.cfg["health"]["seconds"]
        old = [s for s in self.samples if now - s[0] >= span]
        if old:
            base = old[-1]
            self.ups = (tick - base[1]) / (now - base[0])
            self.samples = [s for s in self.samples if s[0] >= base[0]]
        self.ok = (self.ups is None or self.ups >= self.cfg["health"]["ups"]) and rtt < self.cfg["health"]["rtt"]
        if self.ok:
            self.bad_since = None
        elif self.bad_since is None:
            self.bad_since = now
        self.sick = self.bad_since is not None and now - self.bad_since >= span
        return self.ok


# --- the supervisor -------------------------------------------------------------------------

class Supervisor:
    def __init__(self, cfg, state):
        self.cfg, self.state = cfg, state
        self.block = block_of(cfg)
        self.health = Health(cfg)
        self.recipes_at = 0
        self.curve_at = 0
        self.cap_at = time.time()
        self.wanted = 0
        self.provide_at = 0
        self.foreign = foreign_names()

    # sources: every depot chest and the spare chest of the armoury
    def source_points(self):
        out = []
        for d in json.loads(DEPOTS.read_text(encoding="utf-8")):
            out.append({"chest": d["chest"], "stand": d["stand"]})
        for d in self.cfg.get("sources") or []:     # chests set aside for the arsenal (config)
            out.append({"chest": d["chest"], "stand": d["stand"]})
        return out

    def spare(self):
        return next((c for c in self.state["chests"] if c["item"] == "spare"), None)

    def refresh_recipes(self):
        if time.time() - self.recipes_at < 300 and self.state["recipes"]:
            return
        self.state["recipes"] = read_recipes(list(self.cfg["orders"]) + [self.cfg["chest"]] + SUIT_ITEMS)
        self.recipes_at = time.time()

    def observe(self):
        from . import crew, rcon
        t0 = time.time()
        tick = int(rcon.lua("rcon.print(game.tick)").strip())
        t1 = time.time()
        self.health.read(tick, t1 - t0, (t0 + t1) / 2)   # the tick was read about half way
        sources = self.source_points()
        chests = self.state["chests"]
        got = look([s["chest"] for s in sources] + [[c["x"], c["y"]] for c in chests])["chests"]
        got += [{}] * (len(sources) + len(chests) - len(got))
        for s, g in zip(sources, got):
            s["contents"] = g.get("c", {}) if g.get("n") else {}
        stock = {}
        for c, g in zip(chests, got[len(sources):]):
            c["placed"] = bool(g.get("n"))
            c["contents"] = g.get("c", {}) if c["placed"] else {}
            c["empty"] = g.get("e", 0) if c["placed"] else 0
            for item, n in c["contents"].items():
                if c["item"] != "spare":
                    stock[item] = stock.get(item, 0) + n
        spare = self.spare()
        if spare and spare.get("placed"):
            sources.append({"chest": [spare["x"], spare["y"]], "stand": self.block.door([spare["x"], spare["y"]]),
                            "contents": {k: v for k, v in spare["contents"].items() if k in RAW}, "spare": True})
        self.state["stock"] = stock
        depot = {}
        for s in sources:
            for item, n in s["contents"].items():
                if item in RAW:
                    depot[item] = depot.get(item, 0) + n
        self.state["depot"] = depot
        return sources, crew.status()

    def room(self, c, item, to_chest):
        """Units of `item` chest c still takes, less what is on its way."""
        st = stack(self.state["recipes"], item)
        have = c["contents"].get(item, 0)
        partial = (-have) % st
        return c.get("empty", 0) * st + partial - to_chest.get((c["x"], c["y"]), 0)

    def chest_needs(self, recipes):
        """{item: chests} every order (open or met) keeps: its target over one chest's room."""
        out = {}
        for item, o in all_orders(self.cfg, recipes).items():
            target = int(o.get("target", 0)) if isinstance(o, dict) else int(o)
            if target > 0:
                out[item] = math.ceil(target / chest_capacity(self.cfg, recipes, item))
        return out

    def ensure_chests(self, orders, avail, to_chest=None, now=None):
        """Give every open order that can be paid for its chests (and the spare chest first).
        Spots are reused: a spot an order no longer needs (the order closed or its target came
        down) is freed, and a spot given up as blocked is tried again after BAD_RETRY. Without
        this the 80 spots of the block were all held by old orders and failed places, and new
        orders (the suits) never got one (2026-12-20)."""
        chests, cap = self.state["chests"], self.block.capacity()
        to_chest, now = to_chest or {}, now or time.time()
        notes = self.state["notes"]
        notes.pop("block", None)
        for c in chests:
            if c.get("bad") and now - c.get("bad_at", 0) >= BAD_RETRY:
                c["bad"], c["fails"] = False, 0
        need = self.chest_needs(self.state["recipes"])
        # free what no order needs: unplaced spots first, then standing empty chests nothing goes to
        for item in {c["item"] for c in chests} - {"spare", FREE}:
            mine = [c for c in chests if c["item"] == item]
            extra = len(mine) - need.get(item, 0)
            for c in sorted(mine, key=lambda c: (bool(c.get("placed")), -bool(c.get("bad")))):
                if extra <= 0:
                    break
                busy = c.get("placed") and (any(c.get("contents", {}).values())
                                            or to_chest.get((c["x"], c["y"]), 0) > 0)
                if not busy:
                    c["item"] = FREE
                    extra -= 1
        if not self.spare():
            self.take_spot("spare")
        for item, target, have, raw, seconds in orders:
            if any(avail.get(k, 0) < v for k, v in raw.items()):
                continue
            want = need.get(item) or math.ceil(target / chest_capacity(self.cfg, self.state["recipes"], item))
            mine = sum(1 for c in chests if c["item"] == item and not c.get("bad"))
            while mine < want and self.take_spot(item):
                mine += 1
            if mine < want:
                notes["block"] = f"the block is full: {item} has {mine} of {want} chests"

    def take_spot(self, item):
        """Give `item` a chest spot: a free standing chest, else a free spot to build on, else a
        spot never used. False when all of the block's spots are taken (or blocked for now)."""
        chests = self.state["chests"]
        free = [c for c in chests if c["item"] == FREE and not c.get("bad")]
        if free:
            c = max(free, key=lambda c: bool(c.get("placed")))
            c["item"] = item
            return True
        used = {(c["x"], c["y"]) for c in chests}
        for i in range(self.block.capacity()):
            x, y = self.block.chest(i)
            if (x, y) not in used:
                chests.append({"item": item, "x": x, "y": y, "placed": False})
                return True
        return False

    def step(self):
        cfg, state = self.cfg, self.state
        self.refresh_recipes()
        recipes = state["recipes"]
        sources, workers = self.observe()
        crew = state["crew"]
        now = time.time()

        # who is gone, whose trip is over
        state["mine"] = [n for n in state.get("mine", []) if n in workers]
        for name in [n for n in crew if n not in workers]:
            c = crew.pop(name)
            if (c.get("trip") or {}).get("kind") != "home":
                log(f"{name} is gone ({(c.get('trip') or {}).get('kind', 'idle')})")
        # crafters of an earlier run that the state does not know
        for name in state.get("mine", []):
            if name in workers and name not in crew:
                crew[name] = {"trip": None, "errors": 0, "idle": now, "slot": None}
                log(f"{name} taken over from an earlier run")
        lost = []
        for name, c in crew.items():
            w, trip = workers[name], c.get("trip")
            if trip and not trip.get("taken") and not takes_pending(trip, w):
                trip["taken"] = True
                for x, y, item, n in trip.get("takes", []):
                    state["taken"][item] = state["taken"].get(item, 0) + n
            if trip and trip["kind"] == "home":
                if w.get("error"):   # the director takes it over (it hands in at its own chests)
                    log(f"{name}: could not go home ({w['error']}); left to the director")
                    lost.append(name)
            elif trip and trip_over(trip, w):
                if w.get("error"):
                    c["errors"] = c.get("errors", 0) + 1
                    log(f"{name}: {trip['kind']} {trip.get('item', '')} stopped: {w['error']}")
                    if trip["kind"] == "build" and w["error"].startswith("place"):
                        self.bad_spot(trip, w)
                else:
                    c["errors"] = 0
                    if trip["kind"] == "make":
                        state["made"][trip["item"]] = state["made"].get(trip["item"], 0) + trip["units"]
                c["trip"], c["idle"] = None, now

        for name in lost:
            crew.pop(name)
            state["mine"] = [n for n in state["mine"] if n != name]
        held = reserved(crew, workers)
        avail = available(sources, cfg["floors"], held)
        flying, to_chest = inflight(crew, workers)
        orders = open_orders(cfg, recipes, state["stock"], flying)
        if not state.get("stop"):
            self.ensure_chests(orders, avail, to_chest, now)

        # hands: idle crafters first, new ones while the limit and the server allow
        resting = [n for n, c in crew.items() if not c.get("trip")]
        idle = [n for n in resting if crew[n].get("errors", 0) < MAX_ERRORS]
        spawned, wanted = 0, 0
        used = {tuple(c["slot"]) for c in crew.values() if c.get("slot")}
        slots = self.block.slots()
        cap = state["cap"] or cfg["crew"]["start"]
        taken_names = set(workers) | self.foreign | set(crew)

        virtual = []          # trips that could be paid for but have no hands (the limit, a slow server)

        def hand_out(make):
            """Give the trip `make(carried, own slot)` builds to an idle crafter or a new one. True
            when the trip can be paid for (with or without hands for it), False when it cannot."""
            nonlocal spawned, wanted
            from . import crew as crew_api
            name = None
            if idle:
                name = idle[0]
                trip = make(workers[name].get("items") or {}, crew[name].get("slot"))
                if not trip:
                    return False
                idle.pop(0)
                crew_api.order(name, trip["cmds"], replace=True)
            else:
                trip = make({}, None)
                if not trip:
                    return False
                got = names(1, taken_names)
                if len(crew) >= cap or spawned >= cfg["crew"]["spawn_per_pass"] or not self.health.ok or not got:
                    wanted += 1
                    virtual.append(trip)
                    return True
                name = got[0]
                taken_names.add(name)
                out = spawn_with(name, trip.get("slot") or self.block.gate(), trip["cmds"])
                if not out.startswith("ok"):
                    log(f"{name}: spawn answered {out!r}")
                    virtual.append(trip)
                    return True
                state.setdefault("mine", []).append(name)
                crew[name] = {"errors": 0, "slot": None}
                spawned += 1
            wanted += 1
            c = crew[name]
            if c.get("slot"):
                used.discard(tuple(c["slot"]))
            c["trip"], c["slot"] = trip, trip.get("slot")
            if trip.get("slot"):
                used.add(tuple(trip["slot"]))
            c["since"] = now
            return True

        if not state.get("stop"):
            # chests first: nothing can be stored before they stand
            building = {tuple(s) for c in crew.values() if (c.get("trip") or {}).get("kind") == "build" for s in c["trip"]["spots"]}
            todo = [c for c in state["chests"] if not c.get("placed") and not c.get("bad") and c["item"] != FREE
                    and (c["x"], c["y"]) not in building]
            chest_cost = expand(recipes, cfg["chest"])
            while todo and chest_cost:
                part, todo = todo[:BATCH], todo[BATCH:]

                def make(carried, own, part=part):
                    takes = []
                    for item, per in chest_cost[0].items():
                        need = math.ceil(per * len(part)) - carried.get(item, 0)
                        if need > 0:
                            if avail.get(item, 0) < need:
                                return None
                            got = allocate(sources, held, item, need, self.block.gate())
                            if sum(t[3] for t in got) < need:
                                return None
                            takes += got
                    for t in takes:
                        held[(t[0], t[1], t[2])] = held.get((t[0], t[1], t[2]), 0) + t[3]
                        avail[t[2]] = avail.get(t[2], 0) - t[3]
                    extra = deliveries(self.block, state["chests"], {k: v for k, v in carried.items() if k not in RAW})
                    return build_trip(self.block, cfg["chest"], [(c["x"], c["y"]) for c in part], takes, extra)

                if not hand_out(make) or virtual:
                    break

            # the provide order: armoury stock to the logistic network (robots take only from there)
            self.provide(crew, workers, held, hand_out, now, virtual)

            # then the orders, least advanced first, until nothing more can be paid for
            for _ in range(400):
                flying, to_chest = inflight(crew, workers_plus(workers, crew))
                for t in virtual:
                    if t["kind"] == "make":
                        flying[t["item"]] = flying.get(t["item"], 0) + t["units"]
                        to_chest[tuple(t["chest"])] = to_chest.get(tuple(t["chest"]), 0) + t["units"]
                orders = open_orders(cfg, recipes, state["stock"], flying)
                progressed = None
                for item, target, have, raw, seconds in orders:
                    homes = [c for c in state["chests"] if c["item"] == item and c.get("placed")]
                    homes = [(self.room(c, item, to_chest), c) for c in homes]
                    homes = [(r, c) for r, c in homes if r > 0]
                    if not homes:
                        continue

                    def make(carried, own, item=item, target=target, have=have, raw=raw, seconds=seconds, homes=homes):
                        # the chest with a free spot nearest to it
                        best = None
                        for room, c in homes:
                            slot = pick_slot(slots, used, [c["x"], c["y"]], own)
                            if slot and (best is None or math.dist(slot, [c["x"], c["y"]]) < best[0]):
                                best = (math.dist(slot, [c["x"], c["y"]]), room, c, slot)
                        if not best:
                            return None
                        _, room, c, slot = best
                        units = units_for(cfg, recipes, item, target, have, raw, seconds, avail, carried, room)
                        per = int(recipes[item].get("yield") or 1)
                        units -= units % per
                        if not units:
                            return None
                        takes = []
                        for k, each in raw.items():
                            need = math.ceil(each * units) - carried.get(k, 0)
                            if need > 0:
                                got = allocate(sources, held, k, need, [c["x"], c["y"]])
                                if sum(t[3] for t in got) < need:
                                    return None
                                takes += got
                        for t in takes:
                            held[(t[0], t[1], t[2])] = held.get((t[0], t[1], t[2]), 0) + t[3]
                            avail[t[2]] = avail.get(t[2], 0) - t[3]
                        extra = deliveries(self.block, state["chests"],
                                           {k: v for k, v in carried.items() if k not in RAW}, skip=(item,))
                        return make_trip(self.block, item, units, takes, [c["x"], c["y"]], slot, extra, crafts=units // per)

                    progressed = hand_out(make)
                    if progressed:
                        break
                if not progressed:
                    break
        self.wanted = len(virtual)

        # the idle: wait a little for plates, then go home
        from . import crew as crew_api
        spare = self.spare()
        for name in [n for n in resting if n in idle or crew[n].get("errors", 0) >= MAX_ERRORS]:
            c, w = crew[name], workers[name]
            too_many = c.get("errors", 0) >= MAX_ERRORS
            can_store = not w.get("items") or (spare and spare.get("placed"))
            if can_store and (state.get("stop") or too_many or now - c.get("idle", now) > cfg["crew"]["idle_seconds"]):
                trip = home_trip(self.block, state["chests"], w.get("items") or {},
                                 spare if spare and spare.get("placed") else None)
                crew_api.order(name, trip["cmds"], replace=True)
                c["trip"] = trip
                if c.get("slot"):
                    used.discard(tuple(c["slot"]))
                c["slot"] = None
                if too_many:
                    log(f"{name}: stopped {c['errors']} times in a row; sent home")
            elif (not w.get("doing") and not w.get("queued")) or w.get("error"):
                crew_api.order(name, [{"type": "wait", "ticks": WAIT}], replace=True)

        self.account(now, workers, avail)

    def provide(self, crew, workers, held, hand_out, now, virtual):
        """Hand out provide trips (docs/arsenal.md): one per item short in the network, reading the
        logistic chests near the armoury at most every provide.every seconds."""
        pcfg, state = self.cfg.get("provide") or {}, self.state
        items = {k: v for k, v in (pcfg.get("items") or {}).items() if int(v) > 0}
        state["notes"].pop("provide", None)
        if not items:
            return
        if now - self.provide_at >= float(pcfg.get("every", 60)) or not state.get("provide"):
            b = self.block
            got = provide_look((b.x + b.w / 2, b.y + b.h / 2), float(pcfg.get("radius", 40)), list(items))
            state["provide"] = {"at": round(now), "id": got.get("id"), "net": got["net"], "chests": got["chests"]}
            self.provide_at = now
        look = state["provide"]
        if not look.get("chests"):
            state["notes"]["provide"] = f"provide: no storage or passive-provider chest within {pcfg.get('radius', 40)} tiles"
            return
        state["provided"] = [p for p in state.get("provided", []) if now - p[0] < 3600]
        # on its way or delivered since the network was read: trips handed out before the look that
        # are still walking, and everything handed out after it (the count does not show it yet)
        flying = provide_inflight(crew, workers, before=look["at"])
        for k, v in provided_since(state["provided"], look["at"]).items():
            flying[k] = flying.get(k, 0) + v
        needs = provide_needs({**pcfg, "items": items}, look["net"], state["stock"], flying,
                              provided_since(state["provided"], now - 3600), state["recipes"])
        b = self.block
        centre = (b.x + b.w / 2, b.y + b.h / 2)
        for item, units in needs.items():
            dest = provide_dest(look["chests"], item, units, state["recipes"], centre)
            if not dest:
                state["notes"]["provide"] = f"provide: no logistic chest near the armoury has room for {units} {item}"
                continue
            homes = [{"chest": [c["x"], c["y"]], "stand": b.door([c["x"], c["y"]]), "contents": c.get("contents") or {}}
                     for c in state["chests"] if c["item"] == item and c.get("placed")]

            made = []

            def make(carried, own, item=item, units=units, dest=dest, homes=homes, made=made):
                have = carried.get(item, 0)
                takes = allocate(homes, held, item, units - have, [dest["x"], dest["y"]]) if units > have else []
                got = have + sum(t[3] for t in takes)
                if got <= 0:
                    return None
                for t in takes:
                    held[(t[0], t[1], t[2])] = held.get((t[0], t[1], t[2]), 0) + t[3]
                extra = deliveries(self.block, state["chests"],
                                   {k: v for k, v in carried.items() if k not in RAW and k != item})
                made.append(dict(provide_trip(item, min(got, units), takes, dest, extra), t=round(now)))
                return made[-1]

            queued = len(virtual)
            if hand_out(make) and len(virtual) == queued and made:
                units = made[-1]["units"]
                state["provided"].append([round(now), item, units])
                log(f"provide: {units} {item} to the logistic chest at {dest['x']},{dest['y']} "
                    f"(network {look.get('id')} holds {look['net'].get(item, 0)} of {items[item]})")

    def bad_spot(self, trip, worker, now=None):
        """A chest could not be placed: the spot the error names (crew.lua: "blocked at X,Y",
        "cannot build NAME at X,Y") is given up after its second failure, until BAD_RETRY. The
        trip's other spots were never tried and are not blamed (2026-12-20: one blocked spot
        cost all twelve of its batch; 54 of 80 spots were lost that way)."""
        spot = failed_spot(worker.get("error") or "")
        for c in self.state["chests"]:
            if c.get("placed") or [c["x"], c["y"]] not in trip["spots"]:
                continue
            if spot is not None and (abs(c["x"] - spot[0]) > 0.01 or abs(c["y"] - spot[1]) > 0.01):
                continue
            c["fails"] = c.get("fails", 0) + 1
            if c["fails"] >= 2:
                c["bad"], c["bad_at"] = True, round(now or time.time())
                log(f"chest spot {c['x']},{c['y']} given up for {BAD_RETRY // 60} min: {worker.get('error')}")
            if spot is None:
                break           # an error that names no spot: blame the first unplaced one only

    def account(self, now, workers, avail):
        state, cfg = self.state, self.cfg
        h = self.health
        state["health"] = {"ups": h.ups and round(h.ups, 1), "rtt": round(h.rtt or 0, 3), "ok": h.ok}
        working = sum(1 for c in state["crew"].values() if (c.get("trip") or {}).get("kind") in ("make", "build"))
        if now - self.cap_at >= max(60, cfg["health"]["seconds"]) or h.sick and now - self.cap_at >= cfg["health"]["seconds"]:
            cap = next_cap(state["cap"], cfg, not h.sick, self.wanted + working, len(state["crew"]))
            if cap != state["cap"]:
                log(f"crew limit {state['cap']} -> {cap} (UPS {state['health']['ups']}, RCON {state['health']['rtt']} s, "
                    f"{self.wanted + working} hands wanted)")
            state["cap"], self.cap_at = cap, now
        if now - self.curve_at >= 60:
            self.curve_at = now
            state["curve"].append([round(now), len(state["crew"]), working, state["cap"], state["health"]["ups"], state["health"]["rtt"]])
            state["curve"] = state["curve"][-720:]
            state["history"].append([round(now), dict(state["depot"]), dict(state["taken"]), dict(state["stock"])])
            state["history"] = state["history"][-720:]
            log(f"crew {len(state['crew'])} ({working} working, limit {state['cap']}), UPS {state['health']['ups']}, "
                + ", ".join(f"{k} {v}" for k, v in sorted(state["stock"].items())))
        state["avail"] = {k: v for k, v in avail.items() if k in RAW}
        for key, need in (("first", {"submachine-gun": 100, "firearm-magazine": 5000}),):
            if key not in state["milestones"] and all(state["stock"].get(k, 0) >= v for k, v in need.items()):
                state["milestones"][key] = round(now)
                log(f"MILESTONE {key}: " + ", ".join(f"{k} {state['stock'].get(k, 0)}" for k in need))
        state["pid"], state["beat"] = os.getpid(), round(now)
        save_state(state)

    def run(self):
        log(f"arsenal: supervisor up, block at {self.block.x},{self.block.y}, {len(self.state['crew'])} crafters known")
        self.state.pop("stop", None)
        save_state(self.state)
        while True:
            try:
                fresh = load_config()
                fresh["block"] = self.cfg["block"]
                self.cfg = fresh
                try:  # `bin/arsenal stop` leaves a flag in the state file
                    if json.loads(STATE.read_text(encoding="utf-8")).get("stop"):
                        self.state["stop"] = True
                except (OSError, ValueError):
                    pass
                self.step()
                if self.state.get("stop") and not self.state["crew"]:
                    log("arsenal: everyone is home; supervisor ends")
                    self.state["pid"] = None
                    save_state(self.state)
                    return
            except (ConnectionError, OSError, ValueError) as problem:
                log(f"pass failed: {problem!r}"[:300])
                time.sleep(10)
            time.sleep(self.cfg["pass_seconds"])


def failed_spot(error):
    """(x, y) of the place command an error names ("... at 12.5,14.5"), or None."""
    m = re.search(r" at (-?[0-9.]+),(-?[0-9.]+)\s*$", error.strip())
    return (float(m.group(1)), float(m.group(2))) if m else None


def workers_plus(workers, crew):
    """The workers as seen, plus the ones spawned or sent out in this pass (busy by definition)."""
    out = dict(workers)
    for name, c in crew.items():
        trip = c.get("trip")
        if trip and (name not in out or c.get("since", 0) and time.time() - c["since"] < 3):
            out[name] = {"queued": len(trip["cmds"]), "doing": None}
    return out


# --- commands -------------------------------------------------------------------------------

def choose_site(cfg):
    block = Block(0, 0, cfg["cols"], cfg["rows"])
    spot = find_site(ground(), cfg["near"], block.w, block.h)
    if not spot:
        raise SystemExit(f"arsenal: no free {block.w} x {block.h} ground near {cfg['near']}")
    return {"x": spot[0], "y": spot[1]}


def site_clear(cfg):
    """Tiles of the block that something stands on or a plan claims, apart from our own chests."""
    block = block_of(cfg)
    own = {(math.floor(block.chest(i)[0]), math.floor(block.chest(i)[1])) for i in range(block.capacity())}
    return sorted((block.tiles() - own) & ground())


def cmd_run():
    cfg = load_config()
    state = load_state()
    if state.get("pid") and state["pid"] != os.getpid() and alive(state["pid"]) and time.time() - state.get("beat", 0) < 120:
        raise SystemExit(f"arsenal: a supervisor runs already (pid {state['pid']})")
    if not cfg.get("block"):
        cfg["block"] = choose_site(cfg)
        on_disk = {}
        try:
            on_disk = json.loads(CONFIG.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            on_disk = {"orders": DEFAULTS["orders"], "floors": DEFAULTS["floors"], "crew": DEFAULTS["crew"]}
        on_disk["block"] = cfg["block"]
        save_config(on_disk)
        log(f"arsenal: block chosen at {cfg['block']}")
    Supervisor(cfg, state).run()


def cmd_order(item, n):
    try:
        on_disk = json.loads(CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        on_disk = {"orders": dict(DEFAULTS["orders"])}
    orders = on_disk.setdefault("orders", dict(DEFAULTS["orders"]))
    entry = orders.get(item) if isinstance(orders.get(item), dict) else {}
    entry["target"] = int(n)
    orders[item] = entry
    save_config(on_disk)
    print(f"arsenal: {item} target {int(n)}")


def cmd_where(item):
    state = load_state()
    rows = [c for c in state["chests"] if c["item"] == item and c.get("placed")]
    if not rows:
        print(f"arsenal: no chest for {item}")
        return
    for c in rows:
        print(f"{c['x']} {c['y']} {c.get('contents', {}).get(item, 0)}")


def fmt_minutes(m):
    if m is None:
        return "never"
    return f"{m:.0f} min" if m < 120 else f"{m / 60:.1f} h"


def cmd_status():
    cfg, state = load_config(), load_state()
    recipes, stock = state["recipes"], state["stock"]
    crew = state["crew"]
    running = bool(state.get("pid")) and alive(state["pid"]) and time.time() - state.get("beat", 0) < 120
    working = sum(1 for c in crew.values() if (c.get("trip") or {}).get("kind") in ("make", "build"))
    h = state.get("health", {})
    print(f"arsenal: supervisor {'running' if running else 'NOT RUNNING'}; crew {len(crew)} ({working} working, limit "
          f"{state.get('cap')}, max {cfg['crew']['max']}); server {h.get('ups')} UPS, RCON {h.get('rtt')} s"
          f"{'' if h.get('ok', True) else ' (SLOW: no new crafters)'}")
    b = cfg.get("block")
    if b:
        block = block_of(cfg)
        placed = sum(1 for c in state["chests"] if c.get("placed"))
        assigned = sum(1 for c in state["chests"] if c["item"] != FREE)
        bad = sum(1 for c in state["chests"] if c.get("bad"))
        print(f"armoury: tiles {block.x},{block.y} to {block.x + block.w},{block.y + block.h}; chests {placed} standing, "
              f"{assigned} assigned of {block.capacity()}" + (f", {bad} spots blocked for now" if bad else "")
              + f"; {len(block.slots())} standing spots")
    inflow = inflow_rates([[x[0], x[1], x[2]] for x in state["history"]])
    avail = state.get("avail", {})
    print("depots (raw): " + ", ".join(f"{k} {v} (free {avail.get(k, 0)}, +{inflow.get(k, 0):.0f}/min)"
                                       for k, v in sorted(state.get("depot", {}).items())))
    flying = {}
    for c in crew.values():
        t = c.get("trip") or {}
        if t.get("kind") == "make":
            flying[t["item"]] = flying.get(t["item"], 0) + t["units"]
    print(f"{'item':26} {'stock':>7} {'target':>7} {'made':>6} {'s/unit':>6}  ETA / what limits")
    need = {}
    for item, o in all_orders(cfg, recipes).items():
        target = int(o.get("target", 0)) if isinstance(o, dict) else int(o)
        have = stock.get(item, 0)
        cost = expand(recipes, item)
        if cost is None:
            r = recipes.get(item)
            why = "not researched" if r and not r.get("enabled") else "cannot be made by hand" if r else "unknown recipe"
            print(f"{item:26} {have:7} {target:7} {flying.get(item, 0):6} {'-':>6}  skipped: {why}")
            continue
        raw, seconds = cost
        for k, v in raw.items():
            need[k] = need.get(k, 0) + v * max(0, target - have)
        m, why = eta(target, have, seconds, raw, max(state.get("cap") or cfg["crew"]["start"], 1), inflow, avail)
        if have < target and not any(c["item"] == item and c.get("placed") for c in state["chests"]):
            mine = [c for c in state["chests"] if c["item"] == item]
            why = (f"no chest yet ({len(mine)} assigned, building)" if mine else "no chest (the block is full)") + "; then " + why
        cost_text = " ".join(f"{v:g} {k.replace('-plate', '')}" for k, v in raw.items())
        print(f"{item:26} {have:7} {target:7} {flying.get(item, 0):6} {seconds:6.1f}  {fmt_minutes(m)}: {why}  [{cost_text}]")
    pcfg = cfg.get("provide") or {}
    if pcfg.get("items"):
        look, sent = state.get("provide") or {}, provided_since(state.get("provided") or [], time.time() - 3600)
        print(f"provide (network {look.get('id')}, {len(look.get('chests') or [])} logistic chests near): "
              + ", ".join(f"{k} {(look.get('net') or {}).get(k, 0)}/{v} (sent {sent.get(k, 0)} in 1 h)"
                          for k, v in pcfg["items"].items()))
    print("still needed for all orders: " + ", ".join(f"{k} {v:.0f}" for k, v in sorted(need.items())))
    for k, v in state.get("notes", {}).items():
        print(f"note: {v}")
    if state.get("milestones"):
        print("milestones: " + ", ".join(f"{k} at {time.strftime('%H:%M', time.localtime(v))}" for k, v in state["milestones"].items()))


def cmd_stop():
    state = load_state()
    state["stop"] = True
    save_state(state)
    if state.get("pid") and alive(state["pid"]):
        print("arsenal: the supervisor sends everyone home and ends")
        return
    from . import crew as crew_api
    cfg = load_config()
    block = block_of(cfg)
    workers = crew_api.status()
    spare = next((c for c in state["chests"] if c["item"] == "spare" and c.get("placed")), None)
    for name in state["crew"]:
        if name in workers:
            crew_api.order(name, home_trip(block, state["chests"], workers[name].get("items") or {}, spare)["cmds"], replace=True)
    print(f"arsenal: {len(state['crew'])} crafters sent home")


def main():
    args = sys.argv[1:]
    cmd = args[0] if args else "status"
    if cmd == "run":
        cmd_run()
    elif cmd == "status":
        cmd_status()
    elif cmd == "order" and len(args) == 3:
        cmd_order(args[1], args[2])
    elif cmd == "where" and len(args) == 2:
        cmd_where(args[1])
    elif cmd == "site":
        cfg = load_config()
        if cfg.get("block"):
            bad = site_clear(cfg)
            block = block_of(cfg)
            print(f"block at {block.x},{block.y} ({block.w} x {block.h}): " + (f"{len(bad)} tiles taken, first {bad[:5]}" if bad else "ground is free"))
        else:
            print(f"free ground: {choose_site(cfg)}")
    elif cmd == "plan":
        cfg = load_config()
        if not cfg.get("block"):
            raise SystemExit("arsenal: no block yet (bin/arsenal run chooses one)")
        text = json.dumps(plan_json(cfg), indent=1) + "\n"
        if "--write" in args:
            write_atomic(PLANS / f"{PLAN_NAME}.json", text)
            print(f"plans/{PLAN_NAME}.json: {2 * cfg['cols']} chests")
        else:
            print(text, end="")
    elif cmd == "stop":
        cmd_stop()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
