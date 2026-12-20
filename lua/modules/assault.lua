-- Assault: support for clearing an enemy nest with gun turrets carried by crew workers.
--
-- The plan and the stage logic live in agent/assault.py; the workers are ordinary crew
-- workers and get ordinary crew orders. This module adds what has to happen inside the game:
--   ping()                "ok VERSION" (agent/assault.py loads the module again when it differs)
--   survey(x, y, r)       bounded read of a nest: spawners, worms (with their range), units (by
--                         name and where each stands: units_at), fallen workers' corpses and their kit
--   sites(json)           for each [x, y]: whether a gun turret can stand there
--   begin(json)           register an assault {nest = {x, y, r}, workers = {...}, rally = {x, y}}
--   claim(json)           turret spots of ours [{x, y, sx, sy, owner}] (sx, sy: where to stand)
--   release(json)         forget spots [{x, y}]
--   cover(name, json)     [x, y]: where this worker steps back to when hurt (behind its strike's
--                         turrets, outside every worm's range); the rally point when none is set
--   order(name, json)     a replacing crew order (clears the recorded error)
--   equip(name)           gun, ammunition and armour from the inventory into the slots, then the
--                         equipment it carries (shields first, then generators) into the armour's
--                         grid, as a player puts it there (it starts uncharged)
--   throw(name, json)     {x, y, item, count}: the worker throws `count` grenades or capsules of
--                         `item` from its own inventory at (x, y), as a player's throw: only when
--                         the target is within the capsule's range (prototype), one per the
--                         capsule's cooldown (prototype); the game's own projectile does the damage
--   disarm(name)          ... and back, so that nothing is lost when the worker goes home (the
--                         grid's equipment comes out as items first: an armour moved by name is new)
--   state()               everything the planner polls, one JSON
--   focus(x, y)           wave mode: the worm or spawner everybody shoots at
--   finish()              stop watching (the kill counts stay readable through state())
-- While an assault is registered it also, every tick,
--   * keeps its workers from ever looking idle (the director sends idle strangers home),
--   * counts what dies inside the nest area (enemy and ours),
--   * keeps the workers' guns loaded, lets a hurt worker eat a raw fish it carries (as a
--     player does), and walks a worker back to its cover point (else the rally point) when it is
--     hurt or its gun is empty with enemies close. The planner keeps the others fighting.
-- Nothing here damages or removes an enemy: all killing is done by turrets and guns.
local M = {}

local AFIELD = 60   -- tiles beyond the nest radius inside which a worker counts as in the field
local HOLD = 72000 -- ticks of the wait that keeps a worker "busy"
local VERSION = 6   -- agent/assault.py MODULE_VERSION: an older module in the game is loaded again

local function state()
  local s = storage.claude.assault
  if not s then
    s = {claims = {}, kills = {}, lost = {}, errors = {}, retreats = {}}
    storage.claude.assault = s
  end
  return s
end

local function crew_worker(name)
  local c = storage.claude.crew
  local w = c and c.workers[name]
  if w and w.entity and w.entity.valid then return w end
end

local function dist(a, b)
  local dx, dy = a.x - b.x, a.y - b.y
  return math.sqrt(dx * dx + dy * dy)
end

local function round(v) return math.floor(v * 10 + 0.5) / 10 end
local UNITS_AT = 400   -- unit positions a survey or a state() returns at most (bounded output)

local function box(x, y, r)
  return {{x - r, y - r}, {x + r, y + r}}
end

M.ping = function() return "ok " .. VERSION end

M.survey = function(x, y, r)
  r = math.min(r or 50, 80)
  local s, enemy = game.surfaces[1], game.forces.enemy
  local out = {spawners = {}, worms = {}, units = {}, units_at = {}, corpses = {}, tick = game.tick}
  for _, e in pairs(s.find_entities_filtered{force = enemy, area = box(x, y, r)}) do
    local p = e.position
    if e.type == "unit-spawner" then
      table.insert(out.spawners, {name = e.name, x = p.x, y = p.y, hp = round(e.health)})
    elseif e.type == "turret" then
      table.insert(out.worms, {name = e.name, x = p.x, y = p.y, hp = round(e.health),
        range = e.prototype.attack_parameters.range})
    elseif e.type == "unit" then
      out.units[e.name] = (out.units[e.name] or 0) + 1
      if #out.units_at < UNITS_AT then table.insert(out.units_at, {e.name, round(p.x), round(p.y)}) end
    end
  end
  -- Fallen workers' corpses and what they hold (the kit a loot run brings back).
  for _, c in pairs(s.find_entities_filtered{type = "character-corpse", area = box(x, y, r)}) do
    local inv = c.get_inventory(defines.inventory.character_corpse)
    local row = {x = round(c.position.x), y = round(c.position.y), stacks = 0, items = {}}
    if inv then
      row.stacks = #inv - inv.count_empty_stacks()
      for _, stack in pairs(inv.get_contents()) do row.items[stack.name] = (row.items[stack.name] or 0) + stack.count end
    end
    table.insert(out.corpses, row)
  end
  local turret, character = prototypes.entity["gun-turret"], prototypes.entity["character"]
  out.turret = {range = turret.attack_parameters.range, hp = turret.get_max_health()}
  out.character = {build = character.build_distance, reach = character.reach_distance,
    speed = character.running_speed, hp = character.get_max_health()}
  out.evolution = enemy.get_evolution_factor(s)
  out.by_spawners = enemy.get_evolution_factor_by_killing_spawners(s)
  out.destroy_factor = game.map_settings.enemy_evolution.destroy_factor
  out.ours = s.count_entities_filtered{force = "player", area = box(x, y, r)}
    - s.count_entities_filtered{force = "player", area = box(x, y, r), type = "character"}
  return helpers.table_to_json(out)
end

M.sites = function(json)
  local s = game.surfaces[1]
  local out = {}
  for i, p in ipairs(helpers.json_to_table(json)) do
    out[i] = s.can_place_entity{name = "gun-turret", position = {p[1], p[2]}, force = "player"}
  end
  return helpers.table_to_json(out)
end

M.begin = function(json)
  local s = state()
  local p = helpers.json_to_table(json)
  local e = game.forces.enemy
  s.nest, s.workers, s.rally = p.nest, p.workers, p.rally
  s.kills, s.lost, s.errors, s.retreats, s.claims = {}, {}, {}, {}, {}
  s.active, s.started, s.ended, s.abort = true, game.tick, nil, nil
  s.own_ammo = p.own_ammo or 20
  s.priority = p.priority or {}
  s.wave, s.focus, s.atk, s.home = p.wave or false, nil, {}, nil
  s.cover = {}
  s.throws = {}
  s.evolution0 = e.get_evolution_factor(game.surfaces[1])
  return "ok"
end

M.finish = function()
  local s = state()
  s.active = false
  s.ended = game.tick
  return "ok"
end

M.claim = function(json)
  local s = state()
  for _, c in ipairs(helpers.json_to_table(json)) do
    s.claims[c.x .. "," .. c.y] = c
  end
  return "ok"
end

M.cover = function(name, json)
  local s = state()
  local p = helpers.json_to_table(json)
  s.cover = s.cover or {}
  s.cover[name] = p and p[1] and {x = p[1], y = p[2]} or nil
  return "ok"
end

M.release = function(json)
  local s = state()
  for _, c in ipairs(helpers.json_to_table(json)) do
    s.claims[c.x .. "," .. c.y] = nil
  end
  return "ok"
end

local SLOT = {gun = defines.inventory.character_guns, ammo = defines.inventory.character_ammo,
  armor = defines.inventory.character_armor}

M.equip = function(name)
  local w = crew_worker(name)
  if not w then return "unknown" end
  local e = w.entity
  local main = e.get_main_inventory()
  for _, stack in pairs(main.get_contents()) do
    local kind = prototypes.item[stack.name].type
    -- Only the submachine gun's magazines go to the ammunition slot: the rest is for turrets.
    local slot = SLOT[kind] and e.get_inventory(SLOT[kind])
    if slot and (kind ~= "ammo" or slot.is_empty()) then
      local count = stack.count
      if kind == "ammo" then count = math.min(count, storage.claude.assault and storage.claude.assault.own_ammo or 20) end
      local moved = slot.insert{name = stack.name, count = count}
      if moved > 0 then main.remove{name = stack.name, count = moved} end
    end
  end
  -- Equipment into the worn armour's grid: shields first, then the rest, the largest first, each
  -- at the first free spot (the grid's own placement, as shift-clicking it in does).
  local grid = e.grid
  if grid then
    local kit = {}
    for _, stack in pairs(main.get_contents()) do
      local eq = prototypes.item[stack.name].place_as_equipment_result
      if eq then
        table.insert(kit, {item = stack.name, eq = eq.name, n = stack.count,
          shield = eq.type == "energy-shield-equipment" and 1 or 0, size = eq.shape.width * eq.shape.height})
      end
    end
    table.sort(kit, function(a, b)
      if a.shield ~= b.shield then return a.shield > b.shield end
      if a.size ~= b.size then return a.size > b.size end
      return a.item < b.item
    end)
    for _, k in ipairs(kit) do
      for _ = 1, k.n do
        if not grid.put{name = k.eq} then break end
        main.remove{name = k.item, count = 1}
      end
    end
  end
  return "ok"
end

-- The projectile a throwable item makes, its speed, the throw's range and cooldown (prototypes).
local function throwable(item)
  local p = prototypes.item[item]
  local ca = p and p.capsule_action
  local ap = ca and ca.type == "throw" and ca.attack_parameters
  if not ap then return nil end
  local proj, speed
  local function walk(t)
    if type(t) ~= "table" or proj then return end
    if t.type == "projectile" and t.projectile then proj, speed = t.projectile, t.starting_speed or 0.3 return end
    for _, v in pairs(t) do walk(v) end
  end
  walk(ap.ammo_type and ap.ammo_type.action)
  if not proj then return nil end
  return {projectile = proj, speed = speed, range = ap.range, cooldown = ap.cooldown}
end

M.throw = function(name, json)
  local s = state()
  local w = crew_worker(name)
  if not w then return "unknown" end
  local p = helpers.json_to_table(json)
  local t = throwable(p.item)
  if not t then return "not throwable: " .. tostring(p.item) end
  s.throws = s.throws or {}
  s.throws[name] = {x = p.x, y = p.y, item = p.item, left = p.count or 1, thrown = 0, next = game.tick}
  return "ok"
end

-- One throw per cooldown while the worker has the item and the target is within range: the item
-- leaves its inventory and the item's own projectile flies from the character to the target.
local function throw_tick(s, name, w)
  local job = s.throws and s.throws[name]
  if not job or job.left <= 0 or game.tick < job.next then return end
  local e = w.entity
  local t = throwable(job.item)
  local main = e.get_main_inventory()
  if not t or main.get_item_count(job.item) < 1 then
    job.left, job.why = 0, "no " .. job.item .. " left"
    return
  end
  if dist(e.position, job) > t.range then
    job.why = "out of range"
    return
  end
  main.remove{name = job.item, count = 1}
  e.surface.create_entity{name = t.projectile, position = e.position, target = {job.x, job.y}, source = e,
    force = e.force, speed = t.speed, max_range = t.range}
  job.left, job.thrown, job.next, job.why = job.left - 1, job.thrown + 1, game.tick + t.cooldown, nil
end

M.disarm = function(name)
  local w = crew_worker(name)
  if not w then return "unknown" end
  local e = w.entity
  local main = e.get_main_inventory()
  -- The equipment out of the grid first, as items: an armour moved by name (here, crew take and
  -- store) is a new item with an empty grid, so equipment left in it would be lost. A piece that
  -- does not fit in the inventory stays in the grid, and the armour stays worn.
  local keep_armour = false
  local grid = e.grid
  if grid then
    for _, eq in pairs(grid.equipment) do
      local item = eq.prototype.take_result and eq.prototype.take_result.name or eq.name
      if main.can_insert{name = item} then
        local got = grid.take{equipment = eq}
        if got then main.insert{name = got.name or item, count = got.count or 1, quality = got.quality} end
      else
        keep_armour = true
      end
    end
  end
  for kind, id in pairs(SLOT) do
    local slot = e.get_inventory(id)
    if kind == "armor" and keep_armour then slot = nil end
    if slot then
    for _, stack in pairs(slot.get_contents()) do
      local moved = main.insert{name = stack.name, count = stack.count}
      if moved > 0 then slot.remove{name = stack.name, count = moved} end
    end
    end
  end
  return "ok"
end

-- A crew order that replaces what the worker was doing; the planner always ends it with a hold.
M.order = function(name, json)
  state().errors[name] = nil
  return remote.call("claude", "call", "crew", "order", name, json, true, false)
end

local function turret_at(c)
  local found = game.surfaces[1].find_entities_filtered{name = "gun-turret", force = "player", position = {c.x, c.y}}
  return found[1]
end

M.state = function()
  local s = state()
  local surface, enemy = game.surfaces[1], game.forces.enemy
  local out = {tick = game.tick, active = s.active, started = s.started, ended = s.ended,
    kills = s.kills, lost = s.lost, errors = s.errors, retreats = s.retreats, abort = s.abort,
    nest = s.nest, rally = s.rally, names = s.workers,
    evolution = enemy.get_evolution_factor(surface), evolution0 = s.evolution0,
    spawners = {}, worms = {}, turrets = {}, workers = {}, corpses = {}, units = 0, units_at = {}, litter = 0}
  if not s.nest then return helpers.table_to_json(out) end
  local n = s.nest
  local units = {}
  for _, e in pairs(surface.find_entities_filtered{force = enemy, area = box(n.x, n.y, n.r)}) do
    local p = e.position
    if e.type == "unit-spawner" then
      table.insert(out.spawners, {name = e.name, x = p.x, y = p.y, hp = round(e.health)})
    elseif e.type == "turret" then
      table.insert(out.worms, {name = e.name, x = p.x, y = p.y, hp = round(e.health),
        range = e.prototype.attack_parameters.range})
    elseif e.type == "unit" then
      out.units = out.units + 1
      table.insert(units, p)
      if #out.units_at < UNITS_AT then table.insert(out.units_at, {e.name, round(p.x), round(p.y)}) end
    end
  end
  -- How close the nearest enemy unit is to anything of ours in the field.
  local near = 999
  local function watch(p)
    for _, u in pairs(units) do
      local d = dist(u, p)
      if d < near then near = d end
    end
  end
  for _, c in pairs(s.claims) do
    local t = turret_at(c)
    local row = {x = c.x, y = c.y, sx = c.sx, sy = c.sy, owner = c.owner, stands = t ~= nil}
    if t then
      row.hp = round(t.health)
      row.ammo = t.get_inventory(defines.inventory.turret_ammo).get_item_count()
      row.kills = t.kills
      watch(t.position)
    end
    table.insert(out.turrets, row)
  end
  for _, name in pairs(s.workers or {}) do
    local w = crew_worker(name)
    if w then
      local e = w.entity
      local items = {}
      for _, stack in pairs(e.get_main_inventory().get_contents()) do items[stack.name] = stack.count end
      out.workers[name] = {x = round(e.position.x), y = round(e.position.y), hp = round(e.health),
        ammo = e.get_inventory(defines.inventory.character_ammo).get_item_count(),
        gun = e.get_inventory(defines.inventory.character_guns).get_item_count(),
        mags = e.get_item_count("firearm-magazine") + e.get_item_count("piercing-rounds-magazine"),
        doing = w.cmd and w.cmd.type or nil, hold = w.cmd and w.cmd.hold or nil, queued = #w.queue,
        error = s.errors[name], items = items,
        shield = e.grid and round(e.grid.shield) or 0, max_shield = e.grid and round(e.grid.max_shield) or 0,
        throws = s.throws and s.throws[name] and {left = s.throws[name].left, thrown = s.throws[name].thrown,
          why = s.throws[name].why} or nil}
      watch(e.position)
    end
  end
  out.near = round(near)
  for _, c in pairs(surface.find_entities_filtered{type = "character-corpse", area = box(n.x, n.y, n.r)}) do
    table.insert(out.corpses, {x = round(c.position.x), y = round(c.position.y)})
  end
  out.litter = surface.count_entities_filtered{type = "item-entity", area = box(n.x, n.y, n.r)}
  return helpers.table_to_json(out)
end

-- Wave mode: the structure every worker in range shoots at (worm or spawner at x, y).
M.focus = function(x, y)
  state().focus = x and {x = x, y = y} or nil
  return "ok"
end

-- The fight is over and the workers walk home: nobody is sent back to the rally point any more.
M.homebound = function()
  state().home = true
  return "ok"
end

M.abort = function()
  state().abort = true
  return "ok"
end

-- Per tick ----------------------------------------------------------------------------

local function hold(w)
  w.queue = {{type = "wait", ticks = HOLD, hold = true}}
end

local function retreat(s, name, w, why)
  local e = w.entity
  e.walking_state = {walking = false, direction = e.walking_state.direction}
  w.cmd = nil
  local to = (s.cover and s.cover[name]) or s.rally
  w.queue = {{type = "walk", x = to.x, y = to.y, radius = 1.5}, {type = "wait", ticks = HOLD, hold = true}}
  s.retreats[name] = {tick = game.tick, why = why}
end

-- A worker counts as covered when a gun turret of ours stands within COVER tiles (bounded: one
-- small area search, at most once in 15 ticks and only for a worker that has been hit).
local COVER, UNCOVERED_HP = 12, 0.85
local function covered(e)
  return e.surface.count_entities_filtered{name = "gun-turret", force = e.force, position = e.position,
    radius = COVER, limit = 1} > 0
end

-- The health a raw fish gives back, from its capsule action (a negative damage).
local fish_heal
local function fish_amount()
  if fish_heal == nil then
    fish_heal = 0
    local f = prototypes.item["raw-fish"]
    local function walk(t)
      if type(t) ~= "table" then return end
      for k, v in pairs(t) do
        if k == "damage" and type(v) == "table" and v.amount and v.amount < 0 then fish_heal = -v.amount else walk(v) end
      end
    end
    if f and f.capsule_action then walk(f.capsule_action) end
  end
  return fish_heal
end

-- A hurt worker eats one raw fish from its inventory (what a player does with a fish: the fish is
-- used up and gives its health back); at most one a second, the capsule's own cooldown is 30 ticks.
local function eat(w)
  local e = w.entity
  if e.health >= e.max_health * 0.6 or (w.ate and game.tick - w.ate < 60) then return end
  local main = e.get_main_inventory()
  if main.get_item_count("raw-fish") < 1 or fish_amount() <= 0 then return end
  main.remove{name = "raw-fish", count = 1}
  e.health = math.min(e.max_health, e.health + fish_amount())
  w.ate = game.tick
end

M.on_tick = function()
  local s = storage.claude and storage.claude.assault
  if not (s and s.active) then return end
  for _, name in pairs(s.workers) do
    local w = crew_worker(name)
    if w then
      if w.error then
        s.errors[name] = w.error
        w.error = nil
      end
      if not w.cmd and #w.queue == 0 then hold(w) end
      throw_tick(s, name, w)
      if s.wave then
        -- Focus fire with the worker's own gun: a biter at arm's length first, then the
        -- squad's target when it is in gun range, else whatever is nearest.
        local e = w.entity
        local t = s.atk[name]
        if game.tick % 10 == 0 or not (t and t.valid) then
          t = e.surface.find_nearest_enemy{position = e.position, max_distance = 7, force = e.force}
          if not (t and t.type == "unit") then
            t = nil
            if s.focus then
              local f = e.surface.find_entities_filtered{position = s.focus, radius = 1.5, force = "enemy",
                type = {"turret", "unit-spawner"}}[1]
              if f and dist(f.position, e.position) <= 18 then t = f end
            end
            t = t or e.surface.find_nearest_enemy{position = e.position, max_distance = 18, force = e.force}
          end
          s.atk[name] = t
        end
        if t and t.valid then
          e.shooting_state = {state = defines.shooting.shooting_enemies, position = t.position}
        end
      end
      if game.tick % 15 == 0 and not s.home and not (s.retreats[name] and game.tick - s.retreats[name].tick < 600) then
        local e = w.entity
        local surface = e.surface
        local ammo = e.get_inventory(defines.inventory.character_ammo)
        -- Keep the gun fed from the spare magazines of the kind it holds (firearm or piercing).
        local kind = not ammo.is_empty() and ammo[1].valid_for_read and ammo[1].name
        local main = e.get_main_inventory()
        local spare = kind and main.get_item_count(kind) or 0
        if kind and ammo.get_item_count() < 5 and spare > 0 then
          local moved = ammo.insert{name = kind, count = math.min(10, spare)}
          if moved > 0 then main.remove{name = kind, count = moved} end
        end
        eat(w)
        -- Only in the field: a worker still shopping at the base was sent to the rally point
        -- beside the nest, alone, and died there (2026-12-20, たける, east nest).
        local afield = dist(e.position, s.nest) < (s.nest.r or 0) + AFIELD
        if not afield then
        elseif e.health < e.max_health * 0.5 then
          retreat(s, name, w, "hurt")
        elseif e.health < e.max_health * UNCOVERED_HP and not covered(e) then
          -- Hit with no turret of ours close: the garrison came at the worker before its turrets
          -- stood (2026-12-20 12:36, east nest: four workers, no turret, dead in 16 s). Back to
          -- the stage at once, not at half health: a pack of spitters takes 125 HP in a second.
          retreat(s, name, w, "under fire without cover")
        elseif ammo.is_empty() and e.get_inventory(defines.inventory.character_guns).get_item_count() > 0
            and dist(e.position, s.rally) > 6
            and surface.find_nearest_enemy{position = e.position, max_distance = 8, force = e.force} then
          -- An armed worker holds its ground (a submachine gun out-shoots small biters); one
          -- whose gun has run dry does not.
          retreat(s, name, w, "out of ammunition")
        end
      end
    end
  end
end

-- A turret set on a claimed spot shoots worms first (the target priority a player sets in the
-- turret's window): a worm out-ranges and out-lasts the turret, a spawner does neither.
local function built(event)
  local s = storage.claude and storage.claude.assault
  local e = event.entity
  if not (s and s.active and e and e.valid and e.name == "gun-turret") then return end
  if not s.claims[e.position.x .. "," .. e.position.y] then return end
  for i, name in ipairs(s.priority or {}) do e.set_priority_target(i, name) end
end

M.events = {
  [defines.events.script_raised_built] = built,
  [defines.events.on_entity_died] = function(event)
    local s = storage.claude and storage.claude.assault
    if not (s and s.active and s.nest) then return end
    local e = event.entity
    local n = s.nest
    local p = e.position
    if math.abs(p.x - n.x) > n.r or math.abs(p.y - n.y) > n.r then return end
    if e.force.name == "enemy" then
      s.kills[e.name] = (s.kills[e.name] or 0) + 1
    elseif e.force.name == "player" then
      s.lost[e.name] = (s.lost[e.name] or 0) + 1
    end
  end,
}

-- Crash guard (the same in every module): an error raised to the engine from on_tick or an
-- event handler stops the server for every player (twice on 2026-12-19). Each handler runs in
-- pcall; an error is kept in storage.claude.lua_errors (20 at most, repeats counted in n) and
-- agent/sentinel.py reads and clears them (bin/sentinel errors).
local function crash_guard(module, where, fn)
  return function(event)
    local ok, err = pcall(fn, event)
    if ok then return end
    storage.claude = storage.claude or {}
    local c = storage.claude
    c.lua_errors = c.lua_errors or {}
    local list, text = c.lua_errors, tostring(err)
    local last = list[#list]
    if last and last.module == module and last.where == where and last.error == text then
      last.n, last.tick = last.n + 1, game.tick
    elseif #list < 20 then
      list[#list + 1] = {module = module, where = where, error = text, tick = game.tick, n = 1}
    else
      c.lua_errors_dropped = (c.lua_errors_dropped or 0) + 1
    end
  end
end
if M.on_tick then M.on_tick = crash_guard("assault", "on_tick", M.on_tick) end
if M.events then
  local names = {}
  for name, id in pairs(defines.events) do names[id] = name end
  for id, fn in pairs(M.events) do M.events[id] = crash_guard("assault", names[id] or tostring(id), fn) end
end

return M
