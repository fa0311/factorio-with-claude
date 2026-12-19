"""Build a layout from a plan file with one temporary worker.

  bin/build check PLAN [N]        check placeability and print each worker's bill of materials
  bin/build run PLAN [N]          build with N temporary workers at once (default 1) and follow them
  bin/build verify PLAN           report which entities of the plan are missing in the game
  bin/build sweep                 send a worker to pick up everything lying on the ground
  bin/build lumber [N]            send a worker to cut the N nearest trees
  bin/build scrap X1 Y1 X2 Y2 [N] take down what stands in the area and is in no plan
                                  (--dry lists only; --keep=name,name spares those; turrets always stay)

  --partial   build as far as the depot stock reaches instead of refusing (run again later)
  --detach    start the workers and return

A plan is JSON (kept under plans/):

  {"name": "...", "entities": [
     {"item": "assembling-machine-1", "x": -18.5, "y": 35.5, "recipe": "iron-gear-wheel"},
     {"item": "inserter", "x": -16.5, "y": 34.5, "drop": "east"},
     {"item": "wooden-chest", "x": -21.5, "y": 35.5, "put": {"iron-plate": 20}},
     {"item": "transport-belt", "x": 0.5, "y": 0.5, "dir": "east"}]}

`dir` is the entity direction; `drop` turns an inserter so it drops toward that side; `recipe`
sets an assembler; `put` is loaded into the entity once it is placed. Entities that already
stand where the plan puts them are skipped, so a plan can be run again after a partial build.

Materials come from the depot chests (config/depots.json): items found there are taken as they are, the rest is
hand-crafted from the recipes the game reports (the crafting queue makes intermediates).
Everything is checked before the worker is spawned; nothing is half-built on a known problem.
The worker gets the whole job in one order and, once it is idle, the director sends it home.
"""
import json
import math
import sys
import time
from collections import Counter
from pathlib import Path

from . import crew, rcon
from .paths import ROOT

# Where builders fetch materials, in order of preference: [{"chest": [x, y], "stand": [x, y]}]
DEPOTS = json.loads((ROOT / "config" / "depots.json").read_text())
SPAWN = (5, -16)
REACH = 7.5  # place everything within this distance of where the worker stops (build reach is 10)
CLEARANCE = 1.0  # how far a standing spot keeps from any footprint


def lua_json(code):
    out = rcon.lua(code).strip()
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        raise RuntimeError(f"unexpected reply from the game: {out[:500]}")


def load_plan(path):
    plan = json.loads(Path(path).read_text(encoding="utf-8"))
    for i, ent in enumerate(plan["entities"]):
        for key in ("item", "x", "y"):
            if key not in ent:
                raise SystemExit(f"entity {i} has no {key}")
    return plan


# --- game queries -------------------------------------------------------------------------

def survey(plan):
    """One query: per entity whether it can be placed (or already stands), its footprint,
    existing obstacles around the site, the HQ stock and the recipes involved."""
    payload = json.dumps({"entities": plan["entities"], "chests": [d["chest"] for d in DEPOTS]})
    code = r'''
local p = helpers.json_to_table([==[
''' + payload + r''']==])
local s, f = game.surfaces[1], game.forces.player
local out = {entities = {}, obstacles = {}, stock = {}, recipes = {}}
local x1, y1, x2, y2 = 1e9, 1e9, -1e9, -1e9
for i, ent in ipairs(p.entities) do
  local r = {}
  local item = prototypes.item[ent.item]
  local result = item and item.place_result
  if not result then
    r.error = "not a placeable item: " .. ent.item
  else
    local dir = defines.direction[ent.dir or "north"]
    local here = s.find_entities_filtered{name = result.name, position = {ent.x, ent.y}, force = f}
    if #here > 0 and math.abs(here[1].position.x - ent.x) < 0.01 and math.abs(here[1].position.y - ent.y) < 0.01 then
      r.exists = true
      if ent.dir and here[1].direction ~= dir and (here[1].type == "transport-belt" or here[1].type == "splitter") then
        r.rotate = true
      end
    elseif not s.can_place_entity{name = result.name, position = {ent.x, ent.y}, direction = dir, force = f} then
      local what, ours, wild = {}, {}, {}
      local b = result.collision_box
      local area = {{ent.x + b.left_top.x, ent.y + b.left_top.y}, {ent.x + b.right_bottom.x, ent.y + b.right_bottom.y}}
      for _, o in pairs(s.find_entities_filtered{area = area}) do
        if o.type == "tree" or o.type == "simple-entity" then
          table.insert(wild, {x = o.position.x, y = o.position.y})
        elseif o.type ~= "character" and o.type ~= "item-entity" then
          table.insert(what, o.name)
          if o.force == f and o.minable then
            table.insert(ours, {x = o.position.x, y = o.position.y, name = o.name})
          end
        end
      end
      -- replace: our own buildings in the way are mined first (the worker keeps the items).
      local people = s.count_entities_filtered{area = area, type = {"character", "item-entity"}}
      if #wild > 0 then r.clear = wild end -- trees and rocks are cut down first
      -- A belt piece of ours where another kind of belt piece belongs is simply replaced.
      local belts = {["transport-belt"] = true, ["underground-belt"] = true, ["splitter"] = true}
      local swap = belts[result.type] and #what > 0 and #ours == #what
      for _, o in pairs(s.find_entities_filtered{area = area, force = f}) do
        if o.type ~= "character" and not belts[o.type] then swap = false end
      end
      if swap then ent.replace = true end
      if ent.replace and #what > 0 and #ours == #what then
        r.replace = ours
      elseif #what == 0 and #wild > 0 then
        -- nothing else in the way
      elseif #what == 0 and people > 0 and s.count_tiles_filtered{area = area, collision_mask = "water_tile"} == 0 then
        r.waiting = true -- only somebody standing there: the worker waits for them to move on
      else
        r.error = "cannot place " .. result.name .. " at " .. ent.x .. "," .. ent.y .. " (" .. (#what > 0 and table.concat(what, ", ") or "terrain") .. ")"
      end
    end
    if ent.recipe then
      local rec = f.recipes[ent.recipe]
      if not (rec and rec.enabled) then r.error = "recipe not available: " .. ent.recipe end
      if result.type ~= "assembling-machine" then r.error = ent.item .. " takes no recipe" end
    end
    local b = result.collision_box
    r.box = {b.left_top.x, b.left_top.y, b.right_bottom.x, b.right_bottom.y}
    x1, y1 = math.min(x1, ent.x), math.min(y1, ent.y)
    x2, y2 = math.max(x2, ent.x), math.max(y2, ent.y)
  end
  out.entities[i] = r
end
for _, o in pairs(s.find_entities_filtered{area = {{x1 - 12, y1 - 12}, {x2 + 12, y2 + 12}}}) do
  if o.prototype.collision_mask.layers["player"] and o.type ~= "character" then
    local b = o.bounding_box
    table.insert(out.obstacles, {b.left_top.x, b.left_top.y, b.right_bottom.x, b.right_bottom.y})
  end
end
local water = s.find_tiles_filtered{area = {{x1 - 12, y1 - 12}, {x2 + 12, y2 + 12}}, collision_mask = "player"}
for _, t in pairs(water) do
  table.insert(out.obstacles, {t.position.x, t.position.y, t.position.x + 1, t.position.y + 1})
end
for i, c in ipairs(p.chests) do
  local chest = s.find_entities_filtered{position = c, type = "container"}[1]
  local items = {}
  if chest then
    for _, st in pairs(chest.get_inventory(defines.inventory.chest).get_contents()) do
      items[st.name] = (items[st.name] or 0) + st.count
    end
  end
  out.stock[i] = items
end
-- Every recipe that could be needed, for a hand-crafting tree.
local seen = {}
local function walk(name)
  if seen[name] then return end
  seen[name] = true
  local rec = f.recipes[name]
  if not rec then return end
  local ing = {}
  for _, g in pairs(rec.ingredients) do table.insert(ing, {g.name, g.amount}); walk(g.name) end
  local made = 0
  for _, pr in pairs(rec.products) do if pr.name == name then made = pr.amount or 1 end end
  out.recipes[name] = {enabled = rec.enabled, categories = rec.prototype.categories, ingredients = ing, makes = made}
end
for _, ent in ipairs(p.entities) do
  walk(ent.item)
  for item in pairs(ent.put or {}) do walk(item) end
end
rcon.print(helpers.table_to_json(out))
'''
    return lua_json(code)


# --- planning -----------------------------------------------------------------------------

class Stock:
    """What the depot chests hold, shared by every worker of one build."""

    def __init__(self, info):
        self.chests = [Counter(c) if isinstance(c, dict) else Counter() for c in info["stock"]]
        self.recipes = info["recipes"]

    def copy(self):
        other = Stock.__new__(Stock)
        other.chests, other.recipes = [Counter(c) for c in self.chests], self.recipes
        return other


class Kit:
    """One worker's shopping list: what to take from which chest and what to craft."""

    def __init__(self, stock):
        self.stock = stock
        self.takes = Counter()   # (chest index, item) -> count
        self.crafts = Counter()  # recipe -> runs, in first-needed order
        self.spare = Counter()   # crafted but not yet used (a belt recipe makes two)
        self.need = Counter()

    def _take(self, item, n):
        for i, chest in enumerate(self.stock.chests):
            got = min(n, chest[item])
            if got:
                chest[item] -= got
                self.takes[(i, item)] += got
                n -= got
        return n

    def _obtain(self, item, n, top):
        used = min(n, self.spare[item])
        self.spare[item] -= used
        n = self._take(item, n - used)
        if n <= 0:
            return None
        rec = self.stock.recipes.get(item)
        if not rec or "crafting" not in (rec["categories"] or []) or not rec["makes"]:
            return f"short of {n} {item} (not in the depot and not hand-craftable)"
        if not rec["enabled"]:
            return f"need {n} {item}, but its recipe is not researched"
        runs = math.ceil(n / rec["makes"])
        self.spare[item] += runs * rec["makes"] - n
        # Every level is crafted explicitly, ingredients first (see ordered_crafts): leaving
        # intermediates to the crafting queue would let it eat finished items of the same
        # kind, e.g. the inserters meant for placing when a long-handed inserter is made.
        self.crafts[item] += runs
        for ing, amount in rec["ingredients"]:
            problem = self._obtain(ing, amount * runs, False)
            if problem:
                return problem
        return None

    def ordered_crafts(self):
        recipes = self.stock.recipes

        def depth(item):
            rec = recipes.get(item)
            if not rec or item not in self.crafts:
                return 0
            return 1 + max((depth(ing) for ing, _ in rec["ingredients"]), default=0)

        return sorted(self.crafts.items(), key=lambda c: depth(c[0]))

    def add(self, ent):
        """Reserve the materials for one entity. Returns a problem, or None; on a problem
        nothing is reserved."""
        if ent.get("_rotate"):
            return None  # it stands already and only has to be turned
        saved = (self.stock.copy(), Counter(self.takes), Counter(self.crafts), Counter(self.spare))
        wanted = [(ent["item"], 1)] + list((ent.get("put") or {}).items())
        for item, n in wanted:
            problem = self._obtain(item, n, True)
            if problem:
                self.stock.chests, self.takes, self.crafts, self.spare = saved[0].chests, *saved[1:]
                return problem
        for item, n in wanted:
            self.need[item] += n
        return None


def _gap(px, py, box):
    """Distance from a point to an axis-aligned box (x1, y1, x2, y2)."""
    dx = max(box[0] - px, 0, px - box[2])
    dy = max(box[1] - py, 0, py - box[3])
    return math.hypot(dx, dy)


def stands(plan, info, todo):
    """Choose where to stand for each entity: few stops, never on a footprint."""
    boxes = list(info["obstacles"] or []) if isinstance(info["obstacles"], list) else []
    for ent, r in zip(plan["entities"], info["entities"]):
        b = r["box"]
        boxes.append((ent["x"] + b[0], ent["y"] + b[1], ent["x"] + b[2], ent["y"] + b[3]))

    def free(px, py):
        return all(_gap(px, py, b) >= CLEARANCE for b in boxes)

    spots, current = {}, None
    for k, i in enumerate(todo):
        ent = plan["entities"][i]
        if current and math.dist(current, (ent["x"], ent["y"])) <= REACH:
            spots[i] = current
            continue
        best, best_score = None, None
        rest = [plan["entities"][j] for j in todo[k:]]
        for gx in range(-12, 13):
            for gy in range(-12, 13):
                px, py = ent["x"] + gx / 2, ent["y"] + gy / 2
                if math.dist((px, py), (ent["x"], ent["y"])) > REACH or not free(px, py):
                    continue
                # Cover as many of the following entities as possible, in order.
                covered = 0
                for other in rest:
                    if math.dist((px, py), (other["x"], other["y"])) > REACH:
                        break
                    covered += 1
                score = (-covered, math.dist((px, py), (ent["x"], ent["y"])))
                if best_score is None or score < best_score:
                    best, best_score = (px, py), score
        if not best:
            raise SystemExit(f"no free spot to stand near {ent['item']} at {ent['x']},{ent['y']}")
        current = spots[i] = best
    return spots


def orders(plan, info, kit, todo, spots):
    cmds, at = [], None
    for (i, item), n in sorted(kit.takes.items()):
        (cx, cy), stand = DEPOTS[i]["chest"], DEPOTS[i]["stand"]
        if stand != at:
            at = stand
            cmds.append({"type": "walk", "x": stand[0], "y": stand[1], "radius": 1})
        cmds.append({"type": "take", "x": cx, "y": cy, "item": item, "count": n, "need": True})
    for recipe, runs in kit.ordered_crafts():
        cmds.append({"type": "craft", "recipe": recipe, "count": runs})
    current = None
    for i in todo:
        ent = plan["entities"][i]
        if spots[i] != current:
            current = spots[i]
            cmds.append({"type": "walk", "x": current[0], "y": current[1], "radius": 0.3})
        for wild in info["entities"][i].get("clear") or []:
            cmds.append({"type": "fell", "x": wild["x"], "y": wild["y"]})
        for old in info["entities"][i].get("replace") or []:
            cmds.append({"type": "unbuild", "x": old["x"], "y": old["y"], "name": old["name"]})
        if info["entities"][i].get("replace"):
            cmds.append({"type": "pickup", "x": ent["x"], "y": ent["y"], "radius": 2})
        if ent.get("_rotate"):
            cmds.append({"type": "rotate", "x": ent["x"], "y": ent["y"], "dir": ent["dir"]})
            continue
        cmd = {"type": "place", "item": ent["item"], "x": ent["x"], "y": ent["y"]}
        for key in ("dir", "recipe", "drop", "ug", "bar"):
            if key in ent:
                cmd[key] = ent[key]
        cmds.append(cmd)
        for item, n in (ent.get("put") or {}).items():
            cmds.append({"type": "put", "x": ent["x"], "y": ent["y"], "item": item, "count": n})
    return cmds


def effort(item, recipes, _seen=None):
    """Rough hand-crafting work in an item: the raw materials that go into one of it."""
    rec = recipes.get(item)
    if not rec or not rec["makes"] or not rec["ingredients"]:
        return 1
    return 1 + sum(n * effort(ing, recipes) for ing, n in rec["ingredients"]) / rec["makes"]


def split(todo, weights, parts):
    """Cut the list into `parts` consecutive stretches of about equal weight."""
    out, total, acc, current = [], sum(weights) or 1, 0, []
    for i, w in zip(todo, weights):
        current.append(i)
        acc += w
        if acc >= total * (len(out) + 1) / parts and len(out) < parts - 1:
            out.append(current)
            current = []
    if current:
        out.append(current)
    return out


def prepare(path, workers=1, partial=False):
    """Survey the game and split the build into one job per worker.

    The plan is built in its own order. With `partial`, a plan the depot cannot pay for is
    cut at the first entity that is not affordable; otherwise that is an error. The part to
    build is divided into `workers` consecutive stretches, so each worker stays in one area.
    Returns (plan, info, jobs, left) with jobs = [(todo, kit, commands)].
    """
    plan = load_plan(path)
    info = survey(plan)
    errors = [r["error"] for r in info["entities"] if r.get("error")]
    if errors:
        raise SystemExit("cannot build:\n  " + "\n  ".join(errors))
    todo = [i for i, r in enumerate(info["entities"]) if not r.get("exists") or r.get("rotate")]
    for i in todo:
        if info["entities"][i].get("rotate"):
            plan["entities"][i]["_rotate"] = True
    # How far does the depot stock reach?
    probe, afford = Kit(Stock(info)), len(todo)
    for k, i in enumerate(todo):
        problem = probe.add(plan["entities"][i])
        if problem:
            if not partial:
                raise SystemExit(f"cannot build: {problem}\n  (use --partial to build what the stock allows)")
            afford = k
            break
    left = len(todo) - afford
    todo = todo[:afford]
    workers = max(1, min(workers, math.ceil(len(todo) / 8)))
    stock, jobs = Stock(info), []
    for stretch in split(todo, [effort(plan["entities"][i]["item"], info["recipes"]) for i in todo], workers):
        part, kit = [], Kit(stock)
        for i in stretch:
            if kit.add(plan["entities"][i]):
                break  # a rounding loss from splitting the crafts: the next run picks it up
            part.append(i)
        if part:
            jobs.append((part, kit, orders(plan, info, kit, part, stands(plan, info, part))))
    return plan, info, jobs, left


def describe(plan, jobs, left):
    total = sum(len(part) for part, _, _ in jobs)
    print(f"{plan.get('name', 'plan')}: placing {total} of {len(plan['entities'])}"
          + (f", {left} wait for materials" if left else ""))
    for n, (part, kit, cmds) in enumerate(jobs, 1):
        raw = Counter()
        for (_, item), count in kit.takes.items():
            raw[item] += count
        print(f"  worker {n}: {len(part)} entities, {len(cmds)} commands; takes "
              + ", ".join(f"{c} {item}" for item, c in raw.items()))


def verify(plan):
    payload = json.dumps(plan["entities"])
    code = r'''
local p = helpers.json_to_table([==[
''' + payload + r''']==])
local s = game.surfaces[1]
local out = {}
for i, ent in ipairs(p) do
  local result = prototypes.item[ent.item].place_result
  local e = s.find_entities_filtered{name = result.name, position = {ent.x, ent.y}}[1]
  local r = {ok = e ~= nil}
  if e then
    for k, v in pairs(defines.entity_status) do if v == e.status then r.status = k end end
    if e.type == "assembling-machine" then r.recipe = e.get_recipe() and e.get_recipe().name or "none" end
    if e.type == "inserter" then r.drop = {e.drop_position.x - e.position.x, e.drop_position.y - e.position.y} end
  end
  out[i] = r
end
rcon.print(helpers.table_to_json(out))
'''
    return lua_json(code)


def sweep():
    """Send one worker to pick up everything that lies on the ground."""
    spots = lua_json(r'''
local cells = {}
for _, e in pairs(game.surfaces[1].find_entities_filtered{type = "item-entity"}) do
  local k = math.floor(e.position.x / 8) .. "," .. math.floor(e.position.y / 8)
  cells[k] = (cells[k] or 0) + 1
end
local out = {}
for k, n in pairs(cells) do out[#out + 1] = {k, n} end
rcon.print(helpers.table_to_json(out))''')
    if not spots:
        print("nothing on the ground")
        return
    cells = sorted(tuple(map(int, k.split(","))) for k, _ in spots)
    cmds = []
    for cx, cy in cells:
        x, y = cx * 8 + 4, cy * 8 + 4
        cmds.append({"type": "walk", "x": x, "y": y, "radius": 3})
        cmds.append({"type": "pickup", "x": x, "y": y, "radius": 8})
    print(f"{sum(n for _, n in spots)} items in {len(cells)} places")
    return start([(None, None, cmds)], HELPERS)


KEEP = {"gun-turret", "radar", "stone-wall"}


def scrap(x1, y1, x2, y2, workers=2, dry=False, keep=()):
    """Take down everything of ours in the area that no plan file accounts for, except
    defences and whatever is named in `keep`."""
    planned = set()
    for path in (ROOT / "plans").glob("*.json"):
        for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
            planned.add((e["item"], round(e["x"] * 2), round(e["y"] * 2)))
    found = lua_json(f'''
local out = {{}}
for _, e in pairs(game.surfaces[1].find_entities_filtered{{area = {{{{{x1}, {y1}}}, {{{x2}, {y2}}}}}, force = "player"}}) do
  if e.type ~= "character" and e.minable then
    out[#out + 1] = {{name = e.name, x = e.position.x, y = e.position.y}}
  end
end
rcon.print(helpers.table_to_json(out))''') or []
    doomed = [e for e in found if (e["name"], round(e["x"] * 2), round(e["y"] * 2)) not in planned
              and e["name"] not in KEEP and e["name"] not in keep]
    count = Counter(e["name"] for e in doomed)
    print(f"scrapping {len(doomed)} of {len(found)} entities: " + ", ".join(f"{n} {name}" for name, n in count.items()))
    if dry or not doomed:
        return []
    doomed.sort(key=lambda e: (round(e["x"] / 6), e["y"]))
    jobs = []
    for part in split(doomed, [1] * len(doomed), min(workers, math.ceil(len(doomed) / 5))):
        cmds = []
        for e in part:
            cmds.append({"type": "walk", "x": e["x"], "y": e["y"], "radius": 4})
            cmds.append({"type": "unbuild", "x": e["x"], "y": e["y"], "name": e["name"]})
        jobs.append((part, None, cmds))
    return start(jobs, HELPERS)


def lumber(count=30, near=(40, -20)):
    """Send one worker to cut the `count` trees nearest to a point (wood for poles)."""
    from .world import World
    world = World()
    trees = [(x, y) for x, y in world.db.execute("select x, y from entity where type = 'tree'")]
    trees.sort(key=lambda t: math.dist(t, near))
    cmds = []
    for x, y in trees[:count]:
        cmds.append({"type": "walk", "x": x, "y": y, "radius": 3})
        cmds.append({"type": "fell", "x": x, "y": y})
    return start([(None, None, cmds)], HELPERS)


NAMES = ["つむぎ", "いろは", "ここな", "めい", "りこ", "さくら", "ほのか", "あかり"]  # builders
HELPERS = ["もも", "くるみ", "ちよ"]  # sweeping, lumber: the foreman does not wait for these


def start(jobs, pool=None):
    """Spawn one builder per job and hand each its whole order. Returns their names."""
    busy = crew.status()
    names = [n for n in (pool or NAMES) if n not in busy][:len(jobs)]
    if len(names) < len(jobs):
        raise SystemExit("not enough free builder names; wait for the last build to finish")
    for k, (name, (part, kit, cmds)) in enumerate(zip(names, jobs)):
        # Spawn and order in one command, so the director never sees the worker idle.
        out = rcon.lua(
            f'local ok = remote.call("claude", "call", "crew", "spawn", "{name}", {SPAWN[0] + k}, {SPAWN[1]}) '
            f'rcon.print(ok .. " " .. remote.call("claude", "call", "crew", "order", "{name}", '
            f'{crew._lua_value(cmds)}, false, false))').strip()
        if out != "ok ok":
            raise SystemExit(f"could not start {name}: {out}")
    return names


def run(path, workers=1, partial=False, follow=True):
    plan, info, jobs, left = prepare(path, workers, partial)
    describe(plan, jobs, left)
    if not jobs:
        print("nothing to build")
        return True
    names = start(jobs)
    print("building: " + ", ".join(names))
    if not follow:
        return True
    last = {}
    while True:
        current = crew.status()
        active = [n for n in names if n in current]
        if not active:
            break
        for n in active:
            w = current[n]
            line = f"{w.get('doing') or 'idle'}" + (f" ERROR {w['error']}" if w.get("error") else "")
            if line != last.get(n):
                print(f"  {time.strftime('%H:%M:%S')} {n}: {line} ({w['queued']} left)", flush=True)
                last[n] = line
        time.sleep(2)
    result = verify(plan)
    missing = [plan["entities"][i] for i, r in enumerate(result) if not r["ok"]]
    print(f"{len(result) - len(missing)} of {len(result)} entities stand")
    return not missing


def main():
    args = sys.argv[1:]
    flags = {a for a in args if a.startswith("--") or a == "-v"}
    args = [a for a in args if a not in flags]
    if args[:1] == ["sweep"]:
        print(sweep())
        return
    if args[:1] == ["lumber"]:
        print(lumber(int(args[1]) if len(args) > 1 else 30))
        return
    if args[:1] == ["scrap"]:
        keep = next((a[7:].split(",") for a in flags if a.startswith("--keep=")), ())
        print(scrap(*map(float, args[1:5]), workers=int(args[5]) if len(args) > 5 else 2, dry="--dry" in flags, keep=keep))
        return
    if len(args) < 2 or args[0] not in ("check", "run", "verify"):
        sys.exit(__doc__)
    workers = int(args[2]) if len(args) > 2 else 1
    partial = "--partial" in flags
    if args[0] == "check":
        plan, info, jobs, left = prepare(args[1], workers, partial)
        describe(plan, jobs, left)
        if "-v" in flags:
            for _, _, cmds in jobs:
                print(json.dumps(cmds, ensure_ascii=False))
    elif args[0] == "run":
        sys.exit(0 if run(args[1], workers, partial, follow="--detach" not in flags) else 1)
    else:
        plan = load_plan(args[1])
        result = verify(plan)
        for ent, r in zip(plan["entities"], result):
            if "-v" in flags or not r["ok"]:
                print(f"{ent['item']:24} {ent['x']:7} {ent['y']:7}  " + json.dumps(r, ensure_ascii=False))
        print(f"{sum(1 for r in result if r['ok'])} of {len(result)} entities stand")
