-- Crew: characters that Claude drives entirely from the server.
--
-- Each worker has a queue of commands that run one at a time, a tick at a time:
--   walk  {x, y, radius?}            path-find and walk there
--   mine  {name, item?, count}       hand-mine the nearest `name` entity in reach
--   craft {recipe, count}            hand-craft and wait for it to finish
--   place {item, x, y, dir?}         build from the inventory, within build reach
--   put   {x, y, item, count}        move items into the entity at x,y
--   take  {x, y}                     empty the entity at x,y into the inventory
--   wait  {ticks}
--   refuel {x, y, radius?, min?, give?, item?}   top up every burner machine around x,y
-- A queue sent with loop=true starts over whenever it runs out, so a worker can hold a job.
-- Everything is paid for from the worker's own inventory and respects reach.
local M = {}

local function state()
  local s = storage.claude.crew
  if not s then
    s = {workers = {}, paths = {}}
    storage.claude.crew = s
  end
  return s
end

local function dist(a, b)
  local dx, dy = a.x - b.x, a.y - b.y
  return math.sqrt(dx * dx + dy * dy)
end

local function stop(w)
  local e = w.entity
  e.walking_state = {walking = false, direction = e.walking_state.direction}
end

local function done(w)
  w.cmd = nil
end

local function fail(w, message)
  w.error = w.cmd.type .. ": " .. message
  w.cmd = nil
  w.queue = {}
  w.loop = nil
end

local function entity_at(w, x, y)
  local e = w.entity
  for _, found in pairs(e.surface.find_entities_filtered{position = {x, y}, force = e.force}) do
    if found.type ~= "character" then return found end
  end
end

local handlers = {}

local function request_path(w, cmd)
  local e = w.entity
  cmd.waypoints, cmd.index = nil, 1
  cmd.requests = (cmd.requests or 0) + 1
  cmd.path_id = e.surface.request_path{
    bounding_box = e.prototype.collision_box,
    collision_mask = e.prototype.collision_mask,
    start = e.position,
    goal = {x = cmd.x, y = cmd.y},
    force = e.force,
    radius = cmd.radius or 0.5,
    entity_to_ignore = e,
    pathfind_flags = {prefer_straight_paths = true, cache = false},
  }
  state().paths[cmd.path_id] = w.name
end

handlers.walk = function(w, cmd)
  local e = w.entity
  local goal = {x = cmd.x, y = cmd.y}
  if dist(e.position, goal) <= (cmd.radius or 0.5) + 0.4 then
    stop(w)
    return done(w)
  end
  if not cmd.path_id then request_path(w, cmd) end
  if not cmd.waypoints then return end -- the pathfinder has not answered yet

  local target = cmd.waypoints[cmd.index]
  while target and dist(e.position, target) < 0.4 do
    cmd.index = cmd.index + 1
    target = cmd.waypoints[cmd.index]
  end
  if not target then
    stop(w)
    return done(w)
  end

  -- Re-plan when something blocks the way; give up after a few tries.
  local last = cmd.last
  if last and dist(last, e.position) < 0.01 then
    cmd.stuck = (cmd.stuck or 0) + 1
    if cmd.stuck > 45 then
      if cmd.requests >= 4 then
        stop(w)
        return fail(w, "blocked")
      end
      cmd.stuck = 0
      return request_path(w, cmd)
    end
  else
    cmd.stuck = 0
  end
  cmd.last = e.position

  local angle = math.atan2(target.y - e.position.y, target.x - e.position.x)
  local octant = math.floor((angle + math.pi / 8) / (math.pi / 4)) % 8
  e.walking_state = {walking = true, direction = (4 + octant * 2) % 16}
end

handlers.mine = function(w, cmd)
  local e = w.entity
  local item = cmd.item or cmd.name
  cmd.start = cmd.start or e.get_item_count(item)
  if e.get_item_count(item) - cmd.start >= cmd.count then
    e.mining_state = {mining = false}
    return done(w)
  end
  local target = cmd.target
  if not (target and target.valid) then
    local found = e.surface.find_entities_filtered{
      name = cmd.name, type = cmd.entity_type, position = e.position,
      radius = e.resource_reach_distance - 0.3,
    }
    if #found == 0 then return fail(w, "nothing to mine in reach") end
    target = e.surface.get_closest(e.position, found)
    cmd.target, cmd.progress = target, 0
  end
  -- A character without a player cannot hold the mine button, so do the same work by
  -- hand: spend the time the mining would take, then collect the result.
  e.mining_state = {mining = true, position = target.position}
  local needed = target.prototype.mineable_properties.mining_time / e.prototype.mining_speed * 60
  cmd.progress = cmd.progress + 1
  if cmd.progress >= needed then
    e.mine_entity(target, false)
    cmd.target = nil
  end
end

handlers.craft = function(w, cmd)
  local e = w.entity
  if not cmd.started then
    local queued = e.begin_crafting{recipe = cmd.recipe, count = cmd.count}
    if queued == 0 then return fail(w, "cannot craft " .. cmd.recipe) end
    cmd.started = true
  elseif e.crafting_queue_size == 0 then
    done(w)
  end
end

handlers.place = function(w, cmd)
  local e = w.entity
  local position = {x = cmd.x, y = cmd.y}
  local direction = defines.direction[cmd.dir or "north"]
  if e.get_item_count(cmd.item) < 1 then return fail(w, "no " .. cmd.item) end
  if dist(e.position, position) > e.build_distance then return fail(w, "too far") end
  if not e.surface.can_place_entity{name = cmd.item, position = position, direction = direction, force = e.force} then
    return fail(w, "blocked at " .. cmd.x .. "," .. cmd.y)
  end
  e.remove_item{name = cmd.item, count = 1}
  e.surface.create_entity{
    name = cmd.item, position = position, direction = direction, force = e.force, raise_built = true,
  }
  done(w)
end

handlers.put = function(w, cmd)
  local e = w.entity
  local target = entity_at(w, cmd.x, cmd.y)
  if not target then return fail(w, "no entity") end
  if not e.can_reach_entity(target) then return fail(w, "too far") end
  local count = math.min(cmd.count, e.get_item_count(cmd.item))
  if count > 0 then
    local moved = target.insert{name = cmd.item, count = count}
    if moved > 0 then e.remove_item{name = cmd.item, count = moved} end
  end
  done(w)
end

handlers.take = function(w, cmd)
  local e = w.entity
  local target = entity_at(w, cmd.x, cmd.y)
  if not target then return fail(w, "no entity") end
  if not e.can_reach_entity(target) then return fail(w, "too far") end
  local inventory = target.get_output_inventory() or target.get_inventory(defines.inventory.chest)
  if inventory then
    for _, stack in pairs(inventory.get_contents()) do
      local moved = e.insert{name = stack.name, count = stack.count}
      if moved > 0 then inventory.remove{name = stack.name, count = moved} end
    end
  end
  done(w)
end

handlers.refuel = function(w, cmd)
  local e = w.entity
  local item = cmd.item or "coal"
  local have = e.get_item_count(item)
  if have == 0 then return done(w) end
  cmd.skip = cmd.skip or {}
  local best, best_distance
  local machines = e.surface.find_entities_filtered{
    force = e.force, position = {cmd.x, cmd.y}, radius = cmd.radius or 40,
    type = {"mining-drill", "furnace", "boiler", "inserter", "lab", "assembling-machine"},
  }
  for _, machine in pairs(machines) do
    local fuel = machine.burner and machine.get_fuel_inventory()
    if fuel and not cmd.skip[machine.unit_number] and fuel.get_item_count() < (cmd.min or 5) then
      -- Emptiest machine first, so a short supply is spread instead of filling the nearest.
      local d = fuel.get_item_count() * 1000 + dist(machine.position, e.position)
      if not best or d < best_distance then best, best_distance = machine, d end
    end
  end
  if not best then return done(w) end
  if e.can_reach_entity(best) then
    local moved = best.insert{name = item, count = math.min(cmd.give or 5, have)}
    if moved > 0 then
      e.remove_item{name = item, count = moved}
    else
      cmd.skip[best.unit_number] = true
    end
  else
    -- Walk over, then come back to this command.
    table.insert(w.queue, 1, cmd)
    w.cmd = {type = "walk", x = best.position.x, y = best.position.y, radius = 2}
  end
end

handlers.wait = function(w, cmd)
  cmd.left = (cmd.left or cmd.ticks) - 1
  if cmd.left <= 0 then done(w) end
end

M.on_tick = function()
  for name, w in pairs(state().workers) do
    if not (w.entity and w.entity.valid) then
      state().workers[name] = nil
    else
      if not w.cmd and #w.queue == 0 and w.loop then w.queue = helpers.json_to_table(w.loop) end
      if not w.cmd and #w.queue > 0 then w.cmd = table.remove(w.queue, 1) end
      if w.cmd then
        handlers[w.cmd.type](w, w.cmd)
      elseif w.follow then
        local leader = state().workers[w.follow]
        if leader and leader.entity.valid and dist(leader.entity.position, w.entity.position) > 6 then
          local p = leader.entity.position
          w.cmd = {type = "walk", x = p.x, y = p.y, radius = 3}
        end
      end
    end
  end
end

M.events = {
  [defines.events.on_script_path_request_finished] = function(event)
    local s = state()
    local w = s.workers[s.paths[event.id] or ""]
    s.paths[event.id] = nil
    if not (w and w.cmd and w.cmd.path_id == event.id) then return end
    local cmd = w.cmd
    cmd.waypoints, cmd.index = {}, 1
    if event.path then
      for _, point in ipairs(event.path) do table.insert(cmd.waypoints, point.position) end
    end
    -- No route found (or the pathfinder is busy): head straight for the goal.
    table.insert(cmd.waypoints, {x = cmd.x, y = cmd.y})
  end,
}

-- Remote functions ------------------------------------------------------------

local function draw_label(w)
  if w.entity.player then return end -- players already show their name
  w.label = rendering.draw_text{
    text = w.name, surface = w.entity.surface, target = {entity = w.entity, offset = {0, -2.4}},
    color = {1, 1, 1}, alignment = "center", scale = 1.3,
  }
end

local function register(name, entity, color)
  entity.color = color or entity.color
  local w = {name = name, entity = entity, queue = {}}
  state().workers[name] = w
  draw_label(w)
end

M.spawn = function(name, x, y, color)
  if state().workers[name] then return "exists" end
  local surface = game.surfaces[1]
  local position = surface.find_non_colliding_position("character", {x, y}, 10, 0.5) or {x, y}
  local entity = surface.create_entity{name = "character", position = position, force = "player"}
  register(name, entity, color)
  return "ok"
end

M.adopt = function(name, player_name)
  register(name, game.players[player_name].character)
  return "ok"
end

M.rename = function(old, new)
  local s = state()
  local w = s.workers[old]
  if not w or s.workers[new] then return "cannot rename" end
  s.workers[old], s.workers[new] = nil, w
  w.name = new
  for _, other in pairs(s.workers) do
    if other.follow == old then other.follow = new end
  end
  -- Labels drawn before they were tracked cannot be found one by one, so redraw all.
  rendering.clear()
  for _, each in pairs(s.workers) do draw_label(each) end
  return "ok"
end

M.dismiss = function(name)
  local w = state().workers[name]
  if not w then return "unknown" end
  if w.entity.valid and not w.entity.player then
    w.entity.surface.spill_inventory{position = w.entity.position, inventory = w.entity.get_main_inventory()}
    w.entity.destroy()
  end
  state().workers[name] = nil
  return "ok"
end

M.order = function(name, json, replace, loop)
  local w = state().workers[name]
  if not w then return "unknown" end
  w.loop = loop and json or nil
  if replace or loop then
    w.queue, w.cmd = {}, nil
    stop(w)
  end
  w.error = nil
  for _, cmd in ipairs(helpers.json_to_table(json)) do table.insert(w.queue, cmd) end
  return "ok"
end

M.follow = function(name, leader)
  state().workers[name].follow = leader
  return "ok"
end

M.status = function()
  local out = {}
  for name, w in pairs(state().workers) do
    local items = {}
    for _, stack in pairs(w.entity.get_main_inventory().get_contents()) do items[stack.name] = stack.count end
    out[name] = {
      x = math.floor(w.entity.position.x * 10) / 10, y = math.floor(w.entity.position.y * 10) / 10,
      doing = w.cmd and w.cmd.type or nil, queued = #w.queue, error = w.error, items = items,
      job = w.loop and true or nil,
    }
  end
  return helpers.table_to_json(out)
end

return M
