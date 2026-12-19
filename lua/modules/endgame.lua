-- Endgame: the few things the rocket needs that lua/modules/crew.lua cannot do.
--
-- Worker actions ride on the crew's `wait` command, so they are queued like any other
-- command and nothing in crew.lua changes:
--   {type = "wait", ticks = 300, endgame = {["do"] = "modules", x, y, item, count}}
-- While a worker's current command is such a wait, this module does the action once and ends
-- the wait. A problem stops the worker with an error ("endgame: ..."), as a failed crew
-- command does; a wait that runs out before the action could be done fails too. Everything
-- is paid from the worker's own inventory and needs the worker in reach of the entity.
--   modules   {x, y, item, count}    bring the module slots of the entity at x,y to `count` of
--                                    `item`; other modules found there come into the inventory
--   cargo     {x, y, item}           put one `item` (a satellite) into the rocket of the silo
--   wire      {x, y, to = {x, y}, color?}   a red (or green) circuit wire between two entities
--   condition {x, y, signal, signal_type?, comparator, constant}   "enabled if" on a pump (or
--                                    any on/off entity) from its circuit network
-- Remote functions (remote.call("claude", "call", "endgame", fn, ...)):
--   version()          the number agent/rocket.py expects
--   launch(x, y)       LuaEntity.launch_rocket() on the silo at x,y, only when its status is
--                      rocket_ready: what the launch button of the silo window does
--   auto(x, y, on)     the silo's "send to orbit automatically" checkbox
local M = {}

M.version = function() return 4 end

local function entity_at(e, x, y)
  for _, found in pairs(e.surface.find_entities_filtered{position = {x, y}, force = e.force}) do
    if found.type ~= "character" then return found end
  end
end

local function fail(w, message)
  w.error = "endgame: " .. message
  w.cmd = nil
  w.queue = {}
  w.loop = nil
  w.crafts = nil
end

local function crafting(w)
  return w.crafts ~= nil or w.entity.crafting_queue_size > 0
end

-- Each action returns nil when done, "wait", reason to try again next tick, or a problem.
local actions = {}

-- The effects a module is used for: the machine and its recipe must allow each of them.
local GOOD = {speed = 1, productivity = 1, quality = 1, consumption = -1, pollution = -1}

local function module_problem(target, proto)
  if not proto or proto.type ~= "module" then return "not a module" end
  local recipe -- only crafting machines have one (get_recipe raises on a drill or a lab)
  pcall(function() recipe = target.get_recipe() end)
  for effect, sign in pairs(GOOD) do
    local value = proto.module_effects and proto.module_effects[effect]
    if value and value * sign > 0 then
      local allowed = target.prototype.allowed_effects
      if allowed and not allowed[effect] then return target.name .. " does not allow " .. effect end
      local by_recipe = recipe and recipe.prototype.allowed_effects
      if by_recipe and not by_recipe[effect] then return "the recipe " .. recipe.name .. " does not allow " .. effect end
    end
  end
end

actions.modules = function(w, a)
  local e = w.entity
  local target = entity_at(e, a.x, a.y)
  if not target then return "no entity at " .. a.x .. "," .. a.y end
  if not e.can_reach_entity(target) then return "too far from " .. target.name end
  local slots = target.get_module_inventory()
  if not slots then return target.name .. " takes no modules" end
  local problem = module_problem(target, prototypes.item[a.item])
  if problem then return a.item .. ": " .. problem end
  local need = math.min(a.count or #slots, #slots) - slots.get_item_count(a.item)
  if need <= 0 then return nil end
  if e.get_item_count(a.item) < need then
    if crafting(w) then return "wait", "the modules are still being made" end
    return "no " .. a.item .. " (" .. e.get_item_count(a.item) .. " of " .. need .. ")"
  end
  -- Other modules come out first, as a player swapping them would do.
  for _, stack in pairs(slots.get_contents()) do
    if stack.name ~= a.item then
      local moved = e.insert{name = stack.name, count = stack.count, quality = stack.quality}
      if moved > 0 then slots.remove{name = stack.name, count = moved, quality = stack.quality} end
      if moved < stack.count then return "inventory full: cannot take out " .. stack.name end
    end
  end
  local moved = slots.insert{name = a.item, count = need}
  if moved > 0 then e.remove_item{name = a.item, count = moved} end
  if moved < need then return "only " .. moved .. " of " .. need .. " " .. a.item .. " fitted" end
end

actions.cargo = function(w, a)
  local e = w.entity
  local silo = entity_at(e, a.x, a.y)
  if not silo or silo.type ~= "rocket-silo" then return "no silo at " .. a.x .. "," .. a.y end
  if not e.can_reach_entity(silo) then return "too far from the silo" end
  local rocket = silo.get_inventory(defines.inventory.rocket_silo_rocket)
  if not rocket then return "the silo has no rocket inventory" end
  if rocket.get_item_count(a.item) > 0 then return nil end
  if e.get_item_count(a.item) < 1 then return "no " .. a.item end
  if not rocket.can_insert{name = a.item, count = 1} then
    return "wait", "the rocket does not take " .. a.item .. " now (silo status " .. silo.rocket_silo_status .. ")"
  end
  local moved = rocket.insert{name = a.item, count = 1}
  if moved < 1 then return "wait", "the rocket did not take " .. a.item end
  e.remove_item{name = a.item, count = moved}
end

local function circuits(e)
  local tech = e.force.technologies["circuit-network"]
  if not (tech and tech.researched) then return "circuit-network is not researched" end
end

actions.wire = function(w, a)
  local e = w.entity
  local problem = circuits(e)
  if problem then return problem end
  local from, to = entity_at(e, a.x, a.y), entity_at(e, a.to[1], a.to[2])
  if not from then return "no entity at " .. a.x .. "," .. a.y end
  if not to then return "no entity at " .. a.to[1] .. "," .. a.to[2] end
  if not (e.can_reach_entity(from) and e.can_reach_entity(to)) then return "too far" end
  local id = a.color == "green" and defines.wire_connector_id.circuit_green or defines.wire_connector_id.circuit_red
  local c1, c2 = from.get_wire_connector(id, true), to.get_wire_connector(id, true)
  if not (c1 and c2) then return "no circuit connector on " .. (c1 and to.name or from.name) end
  if c1.is_connected_to(c2) then return nil end
  if not c1.can_wire_reach(c2) then return "the wire does not reach from " .. from.name .. " to " .. to.name end
  if not c1.connect_to(c2, true, defines.wire_origin.player) then return "could not connect the wire" end
end

actions.condition = function(w, a)
  local e = w.entity
  local problem = circuits(e)
  if problem then return problem end
  local target = entity_at(e, a.x, a.y)
  if not target then return "no entity at " .. a.x .. "," .. a.y end
  if not e.can_reach_entity(target) then return "too far from " .. target.name end
  local behavior = target.get_or_create_control_behavior()
  if not behavior then return target.name .. " has no circuit control" end
  behavior.circuit_enable_disable = true
  behavior.circuit_condition = {
    first_signal = {type = a.signal_type or "fluid", name = a.signal},
    comparator = a.comparator or ">", constant = a.constant or 0,
  }
end

M.on_tick = function()
  local crew = storage.claude.crew
  if not crew then return end
  for _, w in pairs(crew.workers) do
    local cmd = w.cmd
    local a = cmd and cmd.type == "wait" and cmd.endgame
    if a and not cmd.endgame_done and w.entity and w.entity.valid then
      local action = actions[a["do"]]
      local ok, result, why = pcall(function()
        if not action then return "unknown action " .. tostring(a["do"]) end
        return action(w, a)
      end)
      if not ok then
        fail(w, tostring(result))
      elseif result == nil then
        cmd.endgame_done = true
        cmd.left = 0 -- the crew's wait ends on its next tick
      elseif result ~= "wait" then
        fail(w, result)
      elseif (cmd.left or cmd.ticks or 0) <= 1 then
        fail(w, a["do"] .. " timed out: " .. tostring(why))
      end
    end
  end
end

local function silo_at(x, y)
  return game.surfaces[1].find_entities_filtered{type = "rocket-silo", position = {x, y}, force = "player"}[1]
end

M.launch = function(x, y)
  local silo = silo_at(x, y)
  if not silo then return "no silo" end
  if silo.rocket_silo_status ~= defines.rocket_silo_status.rocket_ready then
    return "not ready: status " .. silo.rocket_silo_status
  end
  local ok, launched = pcall(function() return silo.launch_rocket() end)
  if not ok then return "error: " .. tostring(launched) end
  return launched and "launched" or "refused"
end

M.auto = function(x, y, on)
  local silo = silo_at(x, y)
  if not silo then return "no silo" end
  silo.send_to_orbit_automatically = on and true or false
  return "ok"
end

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
if M.on_tick then M.on_tick = crash_guard("endgame", "on_tick", M.on_tick) end
if M.events then
  local names = {}
  for name, id in pairs(defines.events) do names[id] = name end
  for id, fn in pairs(M.events) do M.events[id] = crash_guard("endgame", names[id] or tostring(id), fn) end
end

return M
