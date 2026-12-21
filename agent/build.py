"""Build a layout from a plan file with one temporary worker.

  bin/build check PLAN [N]        check placeability and print each worker's bill of materials
  bin/build run PLAN [N]          build with N temporary workers at once (default 1) and follow them
  bin/build verify PLAN           report which entities of the plan are missing in the game
  bin/build repair [N]            mend damaged entities with repair packs and rebuild what is gone
                                  from the plans that stand, with N workers (default 2; --dry lists only)
  bin/build sweep [X1 Y1 X2 Y2]   send a worker to pick up everything lying on the ground around
                                  our buildings, or in that area (--dry counts only)
  bin/build lumber [N]            send a worker to cut the N nearest trees
  bin/build unjam X1 Y1 X2 Y2 ITEM  one helper takes ITEM off the belts along that line (a jammed lane)
  bin/build salvage [N]           send N helpers (default 3) to loot fallen workers' corpses away from nests
  bin/build scrap X1 Y1 X2 Y2 [N] take down what stands in the area on no plan's spot
                                  (--dry lists only; --keep=name,name spares those; defences, big poles,
                                  depot chests and roster chests always stay; --turrets takes gun turrets too,
                                  --walls stone walls too: a retired position's)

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
What stands is set right where it differs: a belt is turned, a machine gets the plan's recipe
(the worker takes what it held), and a lower tier of the planned entity (inserter under
fast-inserter, assembling-machine-1 under -2, stone under steel furnace, belt under fast belt)
is upgraded in place, keeping contents and recipe. A higher tier counts as standing. A plan
with `"replaces": ["other-plan"]` is a later version of those plans: where it sets a recipe,
the plans it replaces leave the recipe alone.

Materials come from the depot chests (config/depots.json): items found there are taken as they are, the rest is
hand-crafted from the recipes the game reports (the crafting queue makes intermediates).
Everything is checked before the worker is spawned; nothing is half-built on a known problem.
The worker gets the whole job in one order and, once it is idle, the director sends it home.
"""
import itertools
import json
import math
import sys
import time
from collections import Counter
from pathlib import Path

from . import crew, rcon
from .paths import ROOT

# Where builders fetch materials, in order of preference: [{"chest": [x, y], "stand": [x, y]}]
DEPOTS_FILE = ROOT / "config" / "depots.json"
DEPOTS = json.loads(DEPOTS_FILE.read_text())
_depots_stamp = DEPOTS_FILE.stat().st_mtime
_DEPOTS_LIST = DEPOTS   # the list refresh_depots keeps current (not a stand-in a test put there)


def refresh_depots():
    """Reload config/depots.json when it changed. The list is updated in place, so modules that
    imported DEPOTS see the new one too. A file being rewritten (not valid JSON) keeps the old."""
    global _depots_stamp
    try:
        stamp = DEPOTS_FILE.stat().st_mtime
        if stamp != _depots_stamp and DEPOTS is _DEPOTS_LIST:
            DEPOTS[:] = json.loads(DEPOTS_FILE.read_text())
            _depots_stamp = stamp
    except (OSError, ValueError):
        pass
    return DEPOTS
SPAWN = (5, -16)
REACH = 7.5  # place everything within this distance of where the worker stops (build reach is 10)
NEAR = 8  # a chest this close to a depot stand is emptied from there (reach is 10)
PACK = 300  # health one repair pack mends
CLEARANCE = 1.0  # how far a standing spot keeps from any footprint
# Where nothing is that free (a dense block: furnace rows, refineries side by side, one-tile
# alleys), a spot is looked for again with the narrow rule: the character's own body (0.4 tiles
# wide) plus a margin keeps clear, anywhere within STRETCH of the entity. STRETCH + the walk's
# arrival tolerance (radius 0.3 + 0.4) stays inside the build distance (10).
NARROW_CLEARANCE = 0.45
STRETCH = 9.0
# A walk that finds its stand boxed in stops up to 7 tiles short of it (crew.lua BOXED): from
# there an entity more than BOXED_SAFE from the stand can be out of build reach ("place: too
# far", 2026-12-20: coal-nw-export's splitters). Such an entity gets a walk to itself first,
# with a radius inside the build distance: done at once when the worker is in reach already.
BOXED_SAFE = 2.5
IN_REACH = 9.0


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

# Lua shared by survey and verify: the planned entity, or another tier of it, standing exactly
# at x,y. The second result is true for a lower tier (one that upgrades to the planned one).
STANDING = r'''
local function standing(s, proto, x, y)
  for _, e in pairs(s.find_entities_filtered{type = proto.type, position = {x, y}, force = "player"}) do
    if math.abs(e.position.x - x) < 0.01 and math.abs(e.position.y - y) < 0.01 then
      local tier = proto
      while tier do
        if tier.name == e.name then return e, false end
        tier = tier.next_upgrade
      end
      tier = e.prototype.next_upgrade
      while tier do
        if tier.name == proto.name then return e, true end
        tier = tier.next_upgrade
      end
      -- Poles have no upgrade chain in the game: any pole on the spot serves the plan's pole
      -- (2026-12-20: a medium pole where mall-2 names a small one held the plan for good).
      if proto.type == "electric-pole" then return e, false end
    end
  end
end
'''


def survey(plan, extra=()):
    """One query: per entity whether it can be placed (or already stands, and what differs),
    its footprint, existing obstacles around the site, the HQ stock and the recipes involved
    (also those of the `extra` items)."""
    refresh_depots()   # stock[i] answers DEPOTS[i]: reload only here, before the indices are made
    payload = json.dumps({"entities": plan["entities"], "chests": [d["chest"] for d in DEPOTS],
                          "extra": list(extra)})
    code = STANDING + r'''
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
    local here, lower = standing(s, result, ent.x, ent.y)
    if not here and result.type == "transport-belt" then
      -- Another plan put a splitter here that carries this belt on: the belt counts as standing
      -- (otherwise the two plans swap the piece back and forth for ever).
      local over = s.find_entities_filtered{position = {ent.x, ent.y}, type = "splitter", force = f}[1]
      if over and over.direction == dir then here, lower = over, nil end
    end
    if lower then
      r.upgrade = here.name
    elseif here then
      r.exists = true
      if ent.dir and here.direction ~= dir and (here.type == "transport-belt" or here.type == "splitter") then
        r.rotate = true
      end
      if ent.priority and here.type == "splitter" and here.splitter_output_priority ~= ent.priority then
        r.rotate = true   -- set right like a turn: the rotate command carries the priority
      end
      if ent.wires and here.type == "power-switch" then
        -- a pole beside it was rebuilt: its wire to the switch went with the old pole
        for _, id in ipairs({defines.wire_connector_id.power_switch_left_copper, defines.wire_connector_id.power_switch_right_copper}) do
          local c = here.get_wire_connector(id, false)
          if not c or c.connection_count == 0 then r.rotate = true end
        end
      end
      if ent.wires and here.type == "electric-pole" then
        -- a tie pole the game wired to a fallen pole's ghost only: the wires the plan names are checked
        local mine = here.get_wire_connector(defines.wire_connector_id.pole_copper, true)
        for _, at in ipairs(ent.wires) do
          local other = s.find_entities_filtered{type = "electric-pole", position = {at[1], at[2]}, radius = 0.6, force = f}[1]
          if other and not mine.is_connected_to(other.get_wire_connector(defines.wire_connector_id.pole_copper, true), defines.wire_origin.player) then
            r.rotate = true
          end
        end
      end
      if ent.recipe and here.type == "assembling-machine" then
        local now = here.get_recipe()
        if not now or now.name ~= ent.recipe then r.recipe = true end
      end
    elseif not s.can_place_entity{name = result.name, position = {ent.x, ent.y}, direction = dir, force = f} then
      local what, ours, wild = {}, {}, {}
      local b = result.collision_box
      local l, t, r_, d = b.left_top.x, b.left_top.y, b.right_bottom.x, b.right_bottom.y
      -- The collision box is given facing north: turn it for east and west.
      if dir == defines.direction.east or dir == defines.direction.west then l, t, r_, d = -d, l, -t, r_ end
      local area = {{ent.x + l, ent.y + t}, {ent.x + r_, ent.y + d}}
      for _, o in pairs(s.find_entities_filtered{area = area}) do
        -- Not in the way: corpses and remnants; handled below: trees, rocks, people, litter.
        local skip = {corpse = true, resource = true, tree = true, ["simple-entity"] = true, character = true, ["item-entity"] = true}
        if not skip[o.type] then
          table.insert(what, o.name)
          if o.force == f and o.minable then
            table.insert(ours, {x = o.position.x, y = o.position.y, name = o.name})
          end
        end
      end
      -- Trees and rocks are searched on their own and half a tile wider: the footprint of a
      -- small entity misses the tree that blocks it.
      local wide = {{area[1][1] - 0.5, area[1][2] - 0.5}, {area[2][1] + 0.5, area[2][2] + 0.5}}
      for _, o in pairs(s.find_entities_filtered{area = wide, type = {"tree", "simple-entity"}}) do
        table.insert(wild, {x = o.position.x, y = o.position.y})
      end
      -- replace: our own buildings in the way are mined first (the worker keeps the items).
      local people = s.count_entities_filtered{area = area, type = {"character", "item-entity"}}
      if #wild > 0 then r.clear = wild end -- trees and rocks are cut down first
      -- A belt (or pipe) piece of ours where another kind of belt (or pipe) piece belongs is
      -- simply replaced (2026-12-20: two old pipe-to-ground stood where a rerouted oil line
      -- lays pipe, and the field stayed cut off).
      local belts = {["transport-belt"] = true, ["underground-belt"] = true, ["splitter"] = true}
      local pipes = {["pipe"] = true, ["pipe-to-ground"] = true}
      local kin = belts[result.type] and belts or (pipes[result.type] and pipes) or nil
      local swap = kin and #what > 0 and #ours == #what
      for _, o in pairs(s.find_entities_filtered{area = area, force = f}) do
        if o.type ~= "character" and not (kin and kin[o.type]) then swap = false end
      end
      if swap then ent.replace = true end
      local dry = result.type == "offshore-pump" or s.count_tiles_filtered{area = area, collision_mask = "water_tile"} == 0
      if ent.replace and #what > 0 and #ours == #what then
        r.replace = ours
      elseif #what == 0 and dry and #wild > 0 then
        -- nothing else in the way
      elseif #what == 0 and dry and people > 0 then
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
    -- solid: a character cannot stand on it (belts, rails, landfill are walked over)
    r.solid = result.collision_mask.layers["player"] and true or false
    if not r.exists or r.rotate or r.recipe then -- obstacles matter only around what is still to do
      x1, y1 = math.min(x1, ent.x), math.min(y1, ent.y)
      x2, y2 = math.max(x2, ent.x), math.max(y2, ent.y)
    end
  end
  out.entities[i] = r
end
local around = {{x1 - 12, y1 - 12}, {x2 + 12, y2 + 12}}
for _, o in pairs(x1 <= x2 and s.find_entities_filtered{area = around} or {}) do
  if o.prototype.collision_mask.layers["player"] and o.type ~= "character" then
    local b = o.bounding_box
    table.insert(out.obstacles, {b.left_top.x, b.left_top.y, b.right_bottom.x, b.right_bottom.y})
  end
end
for _, t in pairs(x1 <= x2 and s.find_tiles_filtered{area = around, collision_mask = "player"} or {}) do
  table.insert(out.obstacles, {t.position.x, t.position.y, t.position.x + 1, t.position.y + 1})
end
for i, c in ipairs(p.chests) do
  local chest = s.find_entities_filtered{position = c, type = {"container", "logistic-container"}}[1]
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
for _, item in ipairs(p.extra) do walk(item) end
rcon.print(helpers.table_to_json(out))
'''
    return lua_json(code)


# --- planning -----------------------------------------------------------------------------

class Stock:
    """What the depot chests hold, shared by every worker of one build."""

    def __init__(self, info):
        self.chests = [Counter(c) if isinstance(c, dict) else Counter() for c in info["stock"]]
        self.recipes = info["recipes"]
        self.order = list(range(len(self.chests)))

    def near(self, point):
        """Builders of a plan at POINT shop at the nearest chests first, farther ones only for
        what the near ones lack. No fixed distance: the factory keeps growing. Chests are
        DEPOTS[i]; an unknown index keeps its place."""
        def far(i):
            return math.dist(point, DEPOTS[i]["chest"]) if i < len(DEPOTS) else 0.0
        # nearest first; farther chests only when the near ones lack the item (an outpost whose
        # own depot is still empty must not deadlock waiting for itself)
        self.order = sorted(range(len(self.chests)), key=far)
        return self

    def copy(self):
        other = Stock.__new__(Stock)
        other.chests, other.recipes = [Counter(c) for c in self.chests], self.recipes
        other.order = list(self.order)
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
        for i in self.stock.order:
            chest = self.stock.chests[i]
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
        # A power switch is wired to its two poles by hand: a copper cable per wire (crew.lua).
        cables = [("copper-cable", len(ent["wires"]))] if ent.get("wires") else []
        if ent.get("_adjust") and not cables:
            return None  # it stands already and only has to be turned or given its recipe
        saved = (self.stock.copy(), Counter(self.takes), Counter(self.crafts), Counter(self.spare))
        wanted = ([] if ent.get("_adjust") else [(ent["item"], 1)]) + list((ent.get("put") or {}).items()) + cables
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
        if r.get("solid") is False:
            continue   # a belt to come is walked over like one that stands (the game's obstacles skip them too)
        b = r["box"]
        boxes.append((ent["x"] + b[0], ent["y"] + b[1], ent["x"] + b[2], ent["y"] + b[3]))

    # Boxes by 8-tile cell (a box in every cell it touches): a spot only looks at the boxes of
    # the cells within CLEARANCE of it. The same answer as testing every box, without the
    # half a million distance tests a 70-entity plan took (1.1 s of each foreman survey).
    cell = 8
    grid = {}
    for b in boxes:
        for cx in range(math.floor(b[0] / cell), math.floor(b[2] / cell) + 1):
            for cy in range(math.floor(b[1] / cell), math.floor(b[3] / cell) + 1):
                grid.setdefault((cx, cy), []).append(b)

    def free(px, py, clearance=CLEARANCE):
        seen = set()
        for cx in range(math.floor((px - clearance) / cell), math.floor((px + clearance) / cell) + 1):
            for cy in range(math.floor((py - clearance) / cell), math.floor((py + clearance) / cell) + 1):
                for b in grid.get((cx, cy), ()):
                    if id(b) not in seen:
                        seen.add(id(b))
                        if _gap(px, py, b) < clearance:
                            return False
        return True

    def search(ent, rest, reach, clearance):
        best, best_score = None, None
        n = int(reach * 2)   # half-tile steps over the whole reach
        for gx in range(-n, n + 1):
            for gy in range(-n, n + 1):
                px, py = ent["x"] + gx / 2, ent["y"] + gy / 2
                if math.dist((px, py), (ent["x"], ent["y"])) > reach or not free(px, py, clearance):
                    continue
                # Cover as many of the following entities as possible, in order.
                covered = 0
                for other in rest:
                    if math.dist((px, py), (other["x"], other["y"])) > reach:
                        break
                    covered += 1
                score = (-covered, math.dist((px, py), (ent["x"], ent["y"])))
                if best_score is None or score < best_score:
                    best, best_score = (px, py), score
        return best

    spots, current = {}, None
    for k, i in enumerate(todo):
        ent = plan["entities"][i]
        if current and math.dist(current, (ent["x"], ent["y"])) <= REACH:
            spots[i] = current
            continue
        rest = [plan["entities"][j] for j in todo[k:]]
        # The roomy rule first; in a dense block the narrow one, out to the edge of build reach.
        best = search(ent, rest, REACH, CLEARANCE) or search(ent, rest, STRETCH, NARROW_CLEARANCE)
        if not best:
            raise SystemExit(f"no free spot to stand near {ent['item']} at {ent['x']},{ent['y']}")
        current = spots[i] = best
    return spots


def tour(start, stops, end=None):
    """Order the stops for a short walk from start (on to end, if given): the best order
    for a few stops, nearest first beyond that."""
    if len(stops) <= 7:
        def length(order):
            points = [start, *order] + ([end] if end else [])
            return sum(math.dist(a, b) for a, b in zip(points, points[1:]))
        return list(min(itertools.permutations(stops), key=length))
    order, rest = [], list(stops)
    while rest:
        rest.sort(key=lambda stop: math.dist(order[-1] if order else start, stop))
        order.append(rest.pop(0))
    return order


def fetch(kit, then=None):
    """Commands to collect a kit: one walk past the depot stands, shortest from the spawn
    point toward `then` (where the work starts), emptying every chest in reach of a stand
    from there. The hand-crafting is started last and goes on while the worker walks and builds."""
    stops = {}
    for (i, item), n in sorted(kit.takes.items()):
        chest = DEPOTS[i]["chest"]
        stand = next((s for s in stops if math.dist(s, chest) <= NEAR), tuple(DEPOTS[i]["stand"]))
        stops.setdefault(stand, []).append({"type": "take", "x": chest[0], "y": chest[1], "item": item, "count": n, "need": True})
    cmds = []
    for stand in tour(SPAWN, list(stops), then):
        cmds.append({"type": "walk", "x": stand[0], "y": stand[1], "radius": 1})
        cmds += stops[stand]
    for recipe, runs in kit.ordered_crafts():
        cmds.append({"type": "craft", "recipe": recipe, "count": runs, "bg": True})
    return cmds


def orders(plan, info, kit, todo, spots):
    cmds, current = fetch(kit, spots[todo[0]]), None
    for i in todo:
        ent = plan["entities"][i]
        if spots[i] != current:
            current = spots[i]
            cmds.append({"type": "walk", "x": current[0], "y": current[1], "radius": 0.3})
        if math.dist(current, (ent["x"], ent["y"])) > BOXED_SAFE:
            # in reach even when the walk to the stand stopped short of it (see BOXED_SAFE)
            cmds.append({"type": "walk", "x": ent["x"], "y": ent["y"], "radius": IN_REACH})
        for wild in info["entities"][i].get("clear") or []:
            cmds.append({"type": "fell", "x": wild["x"], "y": wild["y"]})
        for old in info["entities"][i].get("replace") or []:
            cmds.append({"type": "unbuild", "x": old["x"], "y": old["y"], "name": old["name"]})
        if info["entities"][i].get("replace"):
            cmds.append({"type": "pickup", "x": ent["x"], "y": ent["y"], "radius": 2})
        if ent.get("_adjust"):
            cmd = {"type": "rotate", "x": ent["x"], "y": ent["y"]}
            if ent.get("wires"):
                cmd["wires"] = ent["wires"]   # a power switch whose wire to a pole is gone
            elif info["entities"][i].get("rotate"):
                cmd["dir"] = ent.get("dir", "north")
                if ent.get("priority"):
                    cmd["priority"] = ent["priority"]
            if info["entities"][i].get("recipe"):
                cmd["recipe"] = ent["recipe"]
            cmds.append(cmd)
            continue
        cmd = {"type": "place", "item": ent["item"], "x": ent["x"], "y": ent["y"]}
        for key in ("dir", "recipe", "drop", "ug", "bar", "priority", "wires"):
            if key in ent:
                cmd[key] = ent[key]
        if info["entities"][i].get("upgrade"):
            cmd["upgrade"] = True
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


def later_recipes(path):
    """Positions where a later version of this plan (a plan whose `replaces` names it) sets
    the recipe."""
    name, out = Path(path).stem, set()
    for other in (ROOT / "plans").glob("*.json"):
        later = json.loads(other.read_text(encoding="utf-8"))
        if name in later.get("replaces", []):
            out.update((e["x"], e["y"]) for e in later["entities"] if "recipe" in e)
    return out


def prepare(path, workers=1, partial=False, taken=None, floor=None, budget=None):
    """Survey the game and split the build into one job per worker.
    Returns (plan, info, jobs, left) with jobs = [(todo, kit, commands)].
    `taken`: {(chest index, item): n} that teams sent a moment ago are about to take; this
    build is planned on the stock without it. `budget`: {item: n} this plan may draw at most
    of each item named (schedule.allocation's share); items not named are not limited."""
    plan = load_plan(path)
    info = survey(plan)
    later = later_recipes(path)
    for ent, r in zip(plan["entities"], info["entities"]):
        if (ent["x"], ent["y"]) in later:
            r.pop("recipe", None)
    stock = Stock(info)
    for (i, item), n in (taken or {}).items():
        if i < len(stock.chests):
            stock.chests[i][item] = max(0, stock.chests[i][item] - n)
    for item, keep in (floor or {}).items():
        # `floor`: {item: n} stays in the depots (repairs, defence, ammunition pay from it)
        for chest in reversed([stock.chests[i] for i in getattr(stock, "order", range(len(stock.chests)))]):
            cut = min(keep, chest[item])
            chest[item] -= cut
            keep -= cut
    for item, allow in (budget or {}).items():
        order = list(getattr(stock, "order", range(len(stock.chests))))
        have = sum(stock.chests[i][item] for i in order)
        cut = max(0, have - max(0, int(allow)))
        for i in reversed(order):   # the farthest chests are left out first
            if cut <= 0:
                break
            k = min(cut, stock.chests[i][item])
            stock.chests[i][item] -= k
            cut -= k
    jobs, left = arrange(plan, info, stock, workers, partial)
    return plan, info, jobs, left


SIDE = {"north": (0, -1), "east": (1, 0), "south": (0, 1), "west": (-1, 0)}


def drop_tile(ent):
    """Where a plan's inserter lays its items down (the centre of the tile), or None when the
    plan does not say (`drop`) or the entity is not an inserter."""
    if "inserter" not in ent["item"] or ent.get("drop") not in SIDE:
        return None
    reach = 2 if ent["item"].startswith("long-handed") else 1
    dx, dy = SIDE[ent["drop"]]
    return ent["x"] + dx * reach, ent["y"] + dy * reach


def covers(ent, point):
    """Does the entity's footprint hold the point?"""
    from .layout import SIZE
    w, h = SIZE.get(ent["item"], (1, 1))
    if ent.get("dir") in ("east", "west"):
        w, h = h, w
    return abs(point[0] - ent["x"]) < w / 2 and abs(point[1] - ent["y"]) < h / 2


def feeders(entities, target):
    """Indices of the plan's inserters that drop onto the entity `target` (an index)."""
    ent = entities[target]
    out = []
    for i, e in enumerate(entities):
        tile = drop_tile(e) if i != target else None
        if tile and covers(ent, tile):
            out.append(i)
    return out


def feeders_after(entities, todo):
    """The round's order with every inserter after the entity it drops onto, when both are
    placed in this round: an inserter that stands first lays items on the empty spot, and
    the entity can then not be placed there ("blocked at")."""
    at = {i: k for k, i in enumerate(todo)}
    late = {}   # inserter index -> the entity it must follow
    for i in todo:
        tile = drop_tile(entities[i])
        if not tile:
            continue
        for j in todo:
            if j != i and at[j] > at[i] and "inserter" not in entities[j]["item"] and covers(entities[j], tile):
                late[i] = j
                break
    if not late:
        return todo
    out = []
    for i in todo:
        if i in late:
            continue
        out.append(i)
        out += [k for k, j in late.items() if j == i]
    return out


def arrange(plan, info, stock, workers=1, partial=False):
    """Split what the survey found to do into one job per worker.

    The plan is built in its own order. With `partial`, a plan the depot cannot pay for is
    cut at the first entity that is not affordable; otherwise that is an error. The part to
    build is divided into `workers` consecutive stretches, so each worker stays in one area.
    Returns (jobs, left).
    """
    errors = [r["error"] for r in info["entities"] if r.get("error")]
    if errors and partial and all(e.startswith("recipe not available") for e in errors):
        # Build up to the first machine whose recipe is not researched yet; the rest waits.
        first = next(i for i, r in enumerate(info["entities"]) if r.get("error"))
        for r in info["entities"][first:]:
            r.pop("error", None)
            r["exists"] = True
            r.pop("rotate", None)
            r.pop("recipe", None)
        errors = []
    blocked = [r for r in info["entities"] if (r.get("error") or "").startswith("cannot place")]
    if errors and partial and len(blocked) == len(errors) and len(blocked) <= max(10, len(info["entities"]) // 20):
        # A few spots are taken by something no plan knows (a piece another player put down).
        # That must not stop the other 99% of the plan - least of all the repair of what
        # stood. The blocked pieces are left out and reported; bin/lint lists them (occupied).
        plan["_blocked"] = [r["error"] for r in blocked]
        for r in blocked:
            r.pop("error", None)
            r["exists"] = True
            r.pop("rotate", None)
            r.pop("recipe", None)
        errors = []
    if errors:
        raise SystemExit("cannot build:\n  " + "\n  ".join(errors))
    todo = [i for i, r in enumerate(info["entities"]) if not r.get("exists") or r.get("rotate") or r.get("recipe")]
    todo = feeders_after(plan["entities"], todo)
    for i in todo:
        if info["entities"][i].get("exists"):
            plan["entities"][i]["_adjust"] = True
    if todo:
        spots = [(plan["entities"][i]["x"], plan["entities"][i]["y"]) for i in todo]
        stock.near((sum(p[0] for p in spots) / len(spots), sum(p[1] for p in spots) / len(spots)))
    # How far does the depot stock reach?
    probe, afford = Kit(stock.copy()), len(todo)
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
    jobs = []
    for stretch in split(todo, [effort(plan["entities"][i]["item"], info["recipes"]) for i in todo], workers):
        part, kit = [], Kit(stock)
        for i in stretch:
            if kit.add(plan["entities"][i]):
                break  # a rounding loss from splitting the crafts: the next run picks it up
            part.append(i)
        if part:
            jobs.append((part, kit, orders(plan, info, kit, part, stands(plan, info, part))))
    return jobs, left


def describe(plan, jobs, left):
    total = sum(len(part) for part, _, _ in jobs)
    cmds = [cmd for _, _, cmds in jobs for cmd in cmds]
    adjust = sum(1 for cmd in cmds if cmd["type"] == "rotate")
    upgrade = sum(1 for cmd in cmds if cmd.get("upgrade"))
    print(f"{plan.get('name', 'plan')}: placing {total - adjust} of {len(plan['entities'])}"
          + (f" ({upgrade} are upgrades)" if upgrade else "")
          + (f", setting {adjust} right (direction, recipe)" if adjust else "")
          + (f", {left} wait for materials" if left else ""))
    for n, (part, kit, cmds) in enumerate(jobs, 1):
        raw = Counter()
        for (_, item), count in kit.takes.items():
            raw[item] += count
        print(f"  worker {n}: {len(part)} entities, {len(cmds)} commands; takes "
              + ", ".join(f"{c} {item}" for item, c in raw.items()))


def verify(plan):
    payload = json.dumps(plan["entities"])
    code = STANDING + r'''
local p = helpers.json_to_table([==[
''' + payload + r''']==])
local s = game.surfaces[1]
local out = {}
for i, ent in ipairs(p) do
  local proto = prototypes.item[ent.item].place_result
  local e, lower = standing(s, proto, ent.x, ent.y)
  if lower then e = nil end
  if not e and proto.type == "transport-belt" then  -- a splitter of another plan carries the belt on
    local over = s.find_entities_filtered{position = {ent.x, ent.y}, type = "splitter", force = "player"}[1]
    if over and over.direction == defines.direction[ent.dir or "north"] then e = over end
  end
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


AREA_MAX = 512  # a scrap or sweep box is never larger than this a side (bounded RCON calls only)


def base_boxes(margin=1, cell=32):
    """The ground our buildings stand on as boxes [x1, y1, x2, y2]: the 32-tile cells of the
    local map (world.db) that hold something of ours, `margin` cells around them, as runs
    along x. Sweeps search these and nothing else (never the whole surface)."""
    from . import world
    db = world.connect()
    rows = db.execute("select x, y from entity where force = 'player' and type != 'character'").fetchall()
    db.close()
    cells = {(math.floor(x / cell) + i, math.floor(y / cell) + j) for x, y in rows
             for i in range(-margin, margin + 1) for j in range(-margin, margin + 1)}
    boxes = []
    for cy in sorted({c[1] for c in cells}):
        xs = sorted(cx for cx, y in cells if y == cy)
        first = prev = xs[0]
        for cx in xs[1:] + [None]:
            if cx is None or cx != prev + 1 or (cx - first) * cell >= AREA_MAX:
                boxes.append([first * cell, cy * cell, (prev + 1) * cell, (cy + 1) * cell])
                first = cx
            prev = cx
    return boxes


def litter(boxes):
    """Items lying on the ground inside the boxes, per 8-tile cell: {(cx, cy): count}."""
    out = {}
    for i in range(0, len(boxes), 12):  # a few boxes per call keeps every call short
        got = lua_json(r"""
local cells = {}
for _, b in ipairs(helpers.json_to_table('""" + json.dumps(boxes[i:i + 12]) + r"""')) do
  for _, e in pairs(game.surfaces[1].find_entities_filtered{type = "item-entity", area = {{b[1], b[2]}, {b[3], b[4]}}}) do
    local p = e.position
    if p.x >= b[1] and p.x < b[3] and p.y >= b[2] and p.y < b[4] then
      local k = math.floor(p.x / 8) .. "," .. math.floor(p.y / 8)
      cells[k] = (cells[k] or 0) + 1
    end
  end
end
local out = {}
for k, n in pairs(cells) do out[#out + 1] = {k, n} end
rcon.print(helpers.table_to_json(out))""")
        for k, n in got or []:
            cell = tuple(map(int, k.split(",")))
            out[cell] = out.get(cell, 0) + n
    return out


def sweep(area=None, dry=False):
    """Send one worker to pick up everything that lies on the ground around our buildings
    (base_boxes), or inside `area` (x1, y1, x2, y2). Items riding on belts are not on the ground."""
    if area:
        x1, y1, x2, y2 = area
        if x2 - x1 > AREA_MAX or y2 - y1 > AREA_MAX:
            raise SystemExit(f"sweep: the area is over {AREA_MAX} tiles a side")
        boxes = [[x1, y1, x2, y2]]
    else:
        boxes = base_boxes()
    spots = litter(boxes)
    if not spots:
        print("nothing on the ground")
        return []
    cells = sorted(spots)
    print(f"{sum(spots.values())} items in {len(cells)} places: "
          + ", ".join(f"{n} near ({cx * 8 + 4},{cy * 8 + 4})" for (cx, cy), n in sorted(spots.items())[:40]))
    if dry:
        return []
    cmds = []
    at = SPAWN
    rest = [(cx * 8 + 4, cy * 8 + 4) for cx, cy in cells]
    while rest:  # nearest next: a short walk
        rest.sort(key=lambda c: math.dist(at, c))
        at = rest.pop(0)
        cmds.append({"type": "walk", "x": at[0], "y": at[1], "radius": 3})
        cmds.append({"type": "pickup", "x": at[0], "y": at[1], "radius": 8})
    return start([(None, None, cmds)], HELPERS)


SALVAGE_PER_TRIP = 6     # corpses one helper visits before it comes home (a corpse can hold a whole inventory)
SALVAGE_NEST_GAP = 90    # tiles: corpses this near a nest wait until the nest is gone (worms 25-38, biters aggro)


SALVAGE_GUN = 16     # a corpse is looted only with a turret of ours this near (a gun turret reaches 18)


def salvage_targets(nests=None):
    """Character corpses (world.db) not near a nest, nearest to home first: [(x, y)]."""
    from .world import World
    if nests is None:
        try:
            nests = json.loads((ROOT / "runtime" / "threat-nests.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            nests = []
    db = World().db
    corpses = [(x, y) for x, y in db.execute("select x, y from entity where name = 'character-corpse'")]
    # every spawner and worm the map knows, not only the twelve nests of the minute's look, and
    # nothing in an area the operator holds
    from . import autopilot, robots
    grid, pins = robots.enemy_grid(), autopilot.read_pins()
    far = [c for c in corpses if all(math.dist(c, (n["x"], n["y"])) > SALVAGE_NEST_GAP for n in nests)
           and not robots.unsafe(c, grid) and not autopilot.held_at(c[0], c[1], pins)]
    # ... and only under our guns: helpers looting at the open north edge fell to passing attack
    # groups and left corpses of their own (five in three minutes, 2026-12-21 07:14).
    guns = {}
    for x, y in db.execute("select x, y from entity where force = 'player' and type in ('ammo-turret', 'electric-turret')"):
        guns.setdefault((int(x // SALVAGE_GUN), int(y // SALVAGE_GUN)), []).append((x, y))
    far = [c for c in far if any(math.dist(c, g) <= SALVAGE_GUN
                                 for i in (-1, 0, 1) for j in (-1, 0, 1)
                                 for g in guns.get((int(c[0] // SALVAGE_GUN) + i, int(c[1] // SALVAGE_GUN) + j), ()))]
    return sorted(far, key=lambda c: math.dist(c, SPAWN))


def salvage(helpers=3, dry=False, nests=None):
    """Send helpers to the corpses of fallen workers: each corpse holds what its worker carried
    (2026-12-20: 53 corpses north-west held 4,019 iron, 4,095 coal, 2,413 wood and 55 turrets
    while the depots had 80 iron). A helper loots up to SALVAGE_PER_TRIP corpses (crew.lua `loot`
    takes only what fits) and hands everything in when it finishes, like every helper."""
    spots = salvage_targets(nests)
    if not spots:
        print("salvage: no corpse away from the nests")
        return []
    trips = []
    rest = list(spots)
    while rest and len(trips) < helpers:
        at, cmds = rest.pop(0), []
        for _ in range(SALVAGE_PER_TRIP):
            cmds += [{"type": "walk", "x": at[0], "y": at[1], "radius": 1.5}, {"type": "loot"}]
            if not rest:
                break
            rest.sort(key=lambda c: math.dist(c, at))
            if math.dist(rest[0], at) > 60:
                break
            at = rest.pop(0)
        trips.append((None, None, cmds))
    print(f"salvage: {len(spots)} corpses away from the nests; {len(trips)} trips, "
          f"{sum(len(t[2]) // 2 for t in trips)} corpses this time")
    if dry:
        return []
    free = helpers_free()
    if free <= 0:
        raise SystemExit(f"salvage: {HELPERS_OUT} helpers are out already; wait for them")
    return start(trips[:free], HELPERS)


def unjam(x1, y1, x2, y2, item, dry=False):
    """One helper walks the belt from (x1, y1) to (x2, y2) and takes every `item` off it (crew.lua
    take_belt, as a player does over a belt), then hands it in like every helper. For a lane filled
    with the wrong item after its cause is fixed (2026-12-21: iron on the batteries' copper lane)."""
    n = max(1, math.ceil(math.dist((x1, y1), (x2, y2)) / 6))
    cmds = []
    for i in range(n + 1):
        x, y = x1 + (x2 - x1) * i / n, y1 + (y2 - y1) * i / n
        cmds += [{"type": "walk", "x": x, "y": y, "radius": 2},
                 {"type": "take_belt", "x": x, "y": y, "radius": 5, "item": item, "count": 400}]
    print(f"unjam: {n + 1} stops from ({x1:g},{y1:g}) to ({x2:g},{y2:g}), taking {item}")
    if dry:
        return []
    if helpers_free() <= 0:
        raise SystemExit(f"unjam: {HELPERS_OUT} helpers are out already; wait for them")
    return start([(None, None, cmds)], HELPERS)


# Never scrapped by area: defences, and what joins or powers things a plan cannot know about.
KEEP = {"gun-turret", "laser-turret", "flamethrower-turret", "radar", "stone-wall", "rocket-silo",
        "big-electric-pole", "medium-electric-pole", "substation"}
HELPERS_OUT = 8  # helpers working at once at most (sweeps, scraps, lumber together)
TRIP = 60         # inventory stacks a scrapping helper fills before it hands in (a character holds 80)


# Entities that stand for one another on a plan's spot: verify counts any tier of the planned
# entity as standing, so an area scrap keeps every member of the planned entity's family.
FAMILIES = [
    {"transport-belt", "fast-transport-belt", "express-transport-belt", "turbo-transport-belt"},
    {"underground-belt", "fast-underground-belt", "express-underground-belt", "turbo-underground-belt"},
    {"splitter", "fast-splitter", "express-splitter", "turbo-splitter"},
    {"burner-inserter", "inserter", "long-handed-inserter", "fast-inserter", "bulk-inserter", "stack-inserter"},
    {"stone-furnace", "steel-furnace", "electric-furnace"},
    {"small-electric-pole", "medium-electric-pole", "big-electric-pole", "substation"},
    {"assembling-machine-1", "assembling-machine-2", "assembling-machine-3"},
    {"burner-mining-drill", "electric-mining-drill"},
    {"wooden-chest", "iron-chest", "steel-chest"},
    {"rail", "straight-rail", "half-diagonal-rail", "curved-rail-a", "curved-rail-b"},
]
FAMILY = {name: fam for fam in FAMILIES for name in fam}


def protected(named=()):
    """Positions (in half tiles) that an area scrap never touches whatever stands there, and
    what may stand on them: {spot: set of entity names, or None for anything}. A plan's spot
    keeps the planned entity and every tier of its family (verify counts another tier as
    standing); anything else there is in the plan's way and may go. Every depot chest
    (config/depots.json: the builders' stock is in them) and every chest or machine a roster
    job takes from or stores in keeps whatever stands on it (None), except the spots in `named`
    (half tiles): a turret a scrap names one by one goes although a hauler still feeds it (the
    turrets of three bastions retired for fort-nw-sw stayed, 2026-12-21)."""
    spots = {}
    named = set(named)

    def claim(x, y, names):
        key = (round(x * 2), round(y * 2))
        if names is None or spots.get(key, set()) is None:
            spots[key] = None
        else:
            spots.setdefault(key, set()).update(names)

    for path in (ROOT / "plans").glob("*.json"):
        try:
            entities = json.loads(path.read_text(encoding="utf-8"))["entities"]
        except (OSError, ValueError, KeyError):
            raise SystemExit(f"scrap: cannot read {path.name} (being written?); nothing scrapped, try again")
        for e in entities:
            names = {e["item"], e.get("entity") or e["item"]}
            claim(e["x"], e["y"], set().union(*(FAMILY.get(n, {n}) for n in names)))
    for d in json.loads((ROOT / "config" / "depots.json").read_text(encoding="utf-8")):
        claim(d["chest"][0], d["chest"][1], None)
    try:
        roster = json.loads((ROOT / "config" / "roster.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise SystemExit("scrap: cannot read config/roster.json; nothing scrapped, try again")
    for spec in roster.values():
        for c in spec.get("job", []):
            if c.get("type") in ("take", "store", "put") and "x" in c \
                    and (round(c["x"] * 2), round(c["y"] * 2)) not in named:
                claim(c["x"], c["y"], None)
    return spots


def kept(spots, name, x, y):
    """True when an area scrap leaves the entity `name` at x,y alone because of `spots` (protected())."""
    key = (round(x * 2), round(y * 2))
    if key not in spots:
        return False
    return spots[key] is None or name in spots[key]


def load_of(e):
    """Inventory stacks an entity fills when it is mined with what it holds ("holds": {item: n})."""
    return 0.1 + sum(math.ceil(n / 50) for n in (e.get("holds") or {}).values())


def scrap_jobs(doomed, workers=2, hand_in=None):
    """Unbuild commands for the entities [{name, x, y, holds?}], split between the workers. A
    worker mines each one into its inventory with whatever it holds (nothing drops on the
    ground) and picks up anything that did fall. Before its inventory is full (TRIP stacks,
    counted from `holds`) it hands in and comes back: `hand_in(position, items)` gives the
    commands (agent/handin.py); the director has it hand in what is left at the end."""
    doomed = sorted(doomed, key=lambda e: (round(e["x"] / 6), e["y"]))
    weights = [1 + load_of(e) for e in doomed]
    jobs = []
    for part in split(doomed, weights, max(1, min(workers, HELPERS_OUT, math.ceil(len(doomed) / 5)))):
        cmds, load, items = [], 0, Counter()
        for e in part:
            if hand_in and load and load + load_of(e) > TRIP:
                cmds += hand_in((e["x"], e["y"]), dict(items))
                load, items = 0, Counter()
            cmds.append({"type": "walk", "x": e["x"], "y": e["y"], "radius": 4})
            cmds.append({"type": "unbuild", "x": e["x"], "y": e["y"], "name": e["name"]})
            cmds.append({"type": "pickup", "x": e["x"], "y": e["y"], "radius": 2})
            load += load_of(e)
            items[e["name"]] += 1
            items.update(e.get("holds") or {})
        jobs.append((part, None, cmds))
    return jobs


def helpers_free():
    return HELPERS_OUT - sum(1 for n in crew.status() if n in HELPERS)


def scrap(x1, y1, x2, y2, workers=2, dry=False, keep=(), turrets=False, only=None, walls=False):
    """Take down everything of ours in the area that stands on no plan's spot or on a spot
    planned for another kind of entity, except the KEEP kinds, depot and roster chests
    (protected) and whatever is named in `keep` (unless it stands on a spot a plan holds for
    another kind).
    `turrets` lets gun turrets be taken too (the ones a plan no longer lists: take the turret
    out of its plan file first, or the foreman builds it again). `only` limits the scrap to
    those exact (name, x, y), and an entity named there goes even if its kind is kept (a big
    pole that bridges a power switch). The list is always printed; `dry` stops there."""
    if x2 - x1 > AREA_MAX or y2 - y1 > AREA_MAX:
        raise SystemExit(f"scrap: the area is over {AREA_MAX} tiles a side")
    spots = protected({(round(x * 2), round(y * 2)) for n, x, y in only or () if n == "gun-turret"})
    # `walls`: the stone walls of a retired position go too (bastion-hit-28's wall shut the door of the fort that replaced it)
    spare = (KEEP - ({"gun-turret"} if turrets else set()) - ({"stone-wall"} if walls else set())) | set(keep)
    found = lua_json(f"""
local out = {{}}
for _, e in pairs(game.surfaces[1].find_entities_filtered{{area = {{{{{x1}, {y1}}}, {{{x2}, {y2}}}}}, force = "player"}}) do
  if e.type ~= "character" and e.minable then
    local holds = {{}}
    for i = 1, e.get_max_inventory_index() do
      local inv = e.get_inventory(i)
      if inv then for _, st in pairs(inv.get_contents()) do holds[st.name] = (holds[st.name] or 0) + st.count end end
    end
    out[#out + 1] = {{name = e.name, x = e.position.x, y = e.position.y, by = e.last_user and e.last_user.name or "",
                     holds = next(holds) and holds or nil}}
  end
end
rcon.print(helpers.table_to_json(out))""") or []
    wanted = None if only is None else {(n, round(x * 2), round(y * 2)) for n, x, y in only}
    # `keep` spares a kind only where no plan wants something else: a kept pole on a spot that
    # a plan holds for a belt would block that plan for good (x-east-plant, 2026-12-20)
    claimed = lambda e: (round(e["x"] * 2), round(e["y"] * 2)) in spots
    doomed = [e for e in found if not kept(spots, e["name"], e["x"], e["y"])
              and (e["name"] not in spare or wanted is not None or (e["name"] in set(keep) - KEEP and claimed(e)))
              and (wanted is None or (e["name"], round(e["x"] * 2), round(e["y"] * 2)) in wanted)]
    count = Counter(e["name"] for e in doomed)
    print(f"scrapping {len(doomed)} of {len(found)} entities: " + ", ".join(f"{n} {name}" for name, n in count.items()))
    for e in sorted(doomed, key=lambda e: (e["name"], e["x"], e["y"])):
        print(f"  {e['name']:24} {e['x']:7} {e['y']:7}" + (f"  placed by {e['by']}" if e.get("by") else ""))
    if dry or not doomed:
        return []
    free = helpers_free()
    if free <= 0:
        raise SystemExit(f"scrap: {HELPERS_OUT} helpers are out already; wait for them")
    from . import robots
    doomed = robots.deconstruct(doomed)   # robots take down what their network covers
    if not doomed:
        return []
    from . import handin
    depots = handin.load()
    room = handin.room(depots)
    ovens = handin.ovens()
    return start(scrap_jobs(doomed, min(workers, free), lambda pos, items: handin.route(pos, items, depots, room, (), ovens)[0]), HELPERS)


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
    if helpers_free() <= 0:
        raise SystemExit(f"lumber: {HELPERS_OUT} helpers are out already; wait for them")
    return start([(None, None, cmds)], HELPERS)


def damaged(plans):
    """Our entities that have lost health, around everything the plans cover (asked per
    32-tile cell that holds a plan entity, never the whole surface)."""
    cells = sorted({(math.floor(e["x"] / 32), math.floor(e["y"] / 32)) for plan in plans for e in plan["entities"]})
    return lua_json(r'''
local out = {}
for _, c in ipairs(helpers.json_to_table("''' + json.dumps(cells) + r'''")) do
  local area = {{c[1] * 32, c[2] * 32}, {c[1] * 32 + 32, c[2] * 32 + 32}}
  for _, e in pairs(game.surfaces[1].find_entities_filtered{area = area, force = "player"}) do
    local x, y = e.position.x, e.position.y
    if e.type ~= "character" and e.health and e.health < e.max_health
        and math.floor(x / 32) == c[1] and math.floor(y / 32) == c[2] then
      out[#out + 1] = {name = e.name, x = x, y = y, lost = e.max_health - e.health}
    end
  end
end
rcon.print(helpers.table_to_json(out))''') or []


def repair(workers=2, dry=False):
    """Mend what is damaged and rebuild what is gone. One worker takes repair packs (from the
    depots, or hand-made once researched) round the damaged entities, the worst first while
    the packs last; the others rebuild the missing entities of every plan that stands
    (nine tenths or more: the rest of an unfinished plan is the foreman's work)."""
    files = {path.stem: load_plan(path) for path in sorted((ROOT / "plans").glob("*.json"))}
    missing, built = {}, {}
    for name, plan in files.items():
        gone = [ent for ent, r in zip(plan["entities"], verify(plan)) if not r["ok"]]
        if len(gone) * 10 <= len(plan["entities"]):
            built[name] = gone
    for name, gone in built.items():
        # A later version that stands speaks for the plans it replaces.
        if not any(name in files[later].get("replaces", []) for later in built):
            for ent in gone:
                missing.setdefault((ent["x"], ent["y"]), ent)
    hurt = sorted(damaged(files.values()), key=lambda e: -e["lost"])
    print(f"{len(hurt)} damaged, {len(missing)} missing in {len(built)} standing plans")
    if dry:
        for e in hurt:
            print(f"  damaged {e['name']:24} {e['x']:7} {e['y']:7}  -{e['lost']:.0f}")
        for ent in missing.values():
            print(f"  missing {ent['item']:24} {ent['x']:7} {ent['y']:7}")
    if dry or not (hurt or missing):
        return []
    plan = {"name": "repair", "entities": list(missing.values())}
    info = survey(plan, extra=["repair-pack"])
    for ent, r in zip(plan["entities"], info["entities"]):
        if r.get("error"):
            print("  left out: " + r["error"])
    fine = [i for i, r in enumerate(info["entities"]) if not r.get("error")]
    plan["entities"], info["entities"] = [plan["entities"][i] for i in fine], [info["entities"][i] for i in fine]
    stock = Stock(info)
    kit, mended, health, jobs = Kit(stock), [], 0, []
    for e in hurt:
        if health < e["lost"]:
            if kit.add({"item": "repair-pack"}):
                break
            health += PACK
        health -= e["lost"]
        mended.append(e)
    if hurt and not mended:
        print("no repair packs: none in the depots and none can be made")
    if mended:
        route = {(e["x"], e["y"]): e for e in mended}
        cmds = fetch(kit)
        for x, y in tour(SPAWN, list(route)):
            cmds.append({"type": "walk", "x": x, "y": y, "radius": 4})
            cmds.append({"type": "repair", "x": x, "y": y})
        jobs.append((mended, kit, cmds))
        print(f"mending {len(mended)} of {len(hurt)} with {kit.need['repair-pack']} repair packs")
    if plan["entities"]:
        rebuild, left = arrange(plan, info, stock, max(1, workers - len(jobs)), partial=True)
        describe(plan, rebuild, left)
        jobs += rebuild
    return start(jobs) if jobs else []


# Builders: the foreman sends up to director.CREW of them, in teams on several plans at once.
NAMES = ["つむぎ", "いろは", "ここな", "めい", "りこ", "さくら", "ほのか", "あかり",
         "ひなた", "みお", "ゆい", "あおい", "はるか", "すず", "ことね", "まひろ",
         "なぎさ", "しずく", "ちはる", "わかな", "のどか", "みつき", "かんな", "ゆずは"]
# ...and beyond the first 24: names no other pool makes (gang, garrison, explore, assault;
# tests/test_director.py checks that), so the foreman can send hundreds.
_STEMS = ["ちえ", "すみ", "あさ", "たま", "いく", "きく", "うめ", "まつ", "たけ", "つる", "かめ", "ふさ", "とき", "みや", "やえ",
          "ちよ", "きぬ", "しず", "たえ", "ます", "うた", "すず", "みね", "いと", "はな", "もも", "くに", "とよ", "せつ"]
NAMES += [s + e for e in ("こ", "か", "の", "え", "み", "よ", "ほ", "ね") for s in _STEMS]
# sweeping, scrapping, lumber: the foreman does not wait for these
HELPERS = ["もも", "くるみ", "ちよ"] + [s + "な" for s in _STEMS]


def start(jobs, pool=None):
    """Spawn one builder per job and hand each its whole order. Returns their names."""
    busy = crew.status()
    names = [n for n in (pool or NAMES) if n not in busy][:len(jobs)]
    if len(names) < len(jobs):
        raise SystemExit("not enough free builder names; wait for the last build to finish")
    from . import safepath
    for k, (name, (part, kit, cmds)) in enumerate(zip(names, jobs)):
        cmds = safepath.walks(cmds, (SPAWN[0] + k, SPAWN[1]))   # round every nest on the way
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


# Rails, signals, train stops, rolling stock and schedules (agent/rail.py, lua/modules/rail.lua):
# survey, orders, verify and Kit.add learn the rail family here, for every caller of this module.
from . import rail as _rail  # noqa: E402
_rail.install(sys.modules[__name__])


def main():
    args = sys.argv[1:]
    flags = {a for a in args if a.startswith("--") or a == "-v"}
    args = [a for a in args if a not in flags]
    if args[:1] == ["sweep"]:
        print(sweep(tuple(map(float, args[1:5])) if len(args) >= 5 else None, dry="--dry" in flags))
        return
    if args[:1] == ["unjam"]:
        print(unjam(*(float(v) for v in args[1:5]), args[5], dry="--dry" in flags))
        return
    if args[:1] == ["salvage"]:
        print(salvage(int(args[1]) if len(args) > 1 else 3, dry="--dry" in flags))
        return
    if args[:1] == ["lumber"]:
        print(lumber(int(args[1]) if len(args) > 1 else 30))
        return
    if args[:1] == ["scrap"]:
        keep = next((a[7:].split(",") for a in flags if a.startswith("--keep=")), ())
        print(scrap(*map(float, args[1:5]), workers=int(args[5]) if len(args) > 5 else 2, dry="--dry" in flags,
                    keep=keep, turrets="--turrets" in flags, walls="--walls" in flags))
        return
    if args[:1] == ["repair"]:
        print(repair(int(args[1]) if len(args) > 1 else 2, dry="--dry" in flags))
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
