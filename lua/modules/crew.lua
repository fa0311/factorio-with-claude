-- Crew: characters that Claude drives entirely from the server.
--
-- Each worker has a queue of commands that run one at a time, a tick at a time:
--   walk  {x, y, radius?}            path-find and walk there
--   mine  {name, item?, count}       hand-mine the nearest `name` entity in reach
--   craft {recipe, count, bg?}       hand-craft and wait for it to finish; with bg the crafting
--                                    runs while the next commands go on (place and put wait
--                                    for an item that is still being made)
--   place {item, x, y, dir?, recipe?, drop?, ug?, bar?, upgrade?}  build from the inventory,
--                                    within build reach; recipe sets an assembler, drop turns an
--                                    inserter to drop toward that side (north/east/south/west);
--                                    upgrade fast-replaces the lower tier standing there
--   unbuild {x, y, name?}            mine our own building at x,y back into the inventory
--   rotate {x, y, dir?, recipe?}     turn a building that stands, or give it another recipe
--   repair {x, y}                    mend the entity at x,y with repair packs from the inventory
--   fell {x, y}                      cut down the tree or rock at x,y
--   pickup {x, y, radius?}           pick up items lying on the ground
--   put   {x, y, item, count}        move items into the entity at x,y
--   take  {x, y}                     empty the entity at x,y into the inventory
--   wait  {ticks}
--   brave {}                         never flee from enemies again (scouts far from the base)
--   loot  {}                         pick up everything from fallen workers within reach
--   leave {}                         go home: the worker is removed (store items first)
--   arm   {}                         move guns and ammo from the inventory into the weapon slots
-- Armed workers shoot at any enemy that comes close, whatever else they are doing.
--   take  {x, y, item, count}        take only that much of one item
--   store {x, y}                     put the whole inventory into the entity at x,y
--   give  {to, item, count}          hand items to another worker within reach
--   refuel {x, y, radius?, min?, give?, item?}   top up every burner machine around x,y
--   feed  {x, y, entity, item, radius?, give?, max?, recipe?}  share an ingredient among machines
--                                    (only those that take it; with recipe, only those on it)
--   collect {x, y, entity, radius?, min?}  empty the output of every such machine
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

-- Timing (bin/perf, docs/perf.md). Off unless M.perf_start was called: then each part of the
-- tick is timed with a LuaProfiler until M.perf_report prints the sums. The timers live outside
-- storage and change nothing in the game, so a client that joins meanwhile stays in sync.
local perf

local function lap(key)
  local sp = perf.sp
  sp.stop()
  local acc = perf.acc[key]
  if not acc then
    acc = helpers.create_profiler(true)
    perf.acc[key], perf.calls[key] = acc, 0
  end
  acc.add(sp)
  perf.calls[key] = perf.calls[key] + 1
  sp.reset()
end

-- Ticks a character takes to mine `target` by hand. Reading mineable_properties builds a whole
-- table (about 7 us), so the handlers ask once per target and keep the answer in the command.
local function mining_ticks(e, target, default)
  return (target.prototype.mineable_properties.mining_time or default) / e.prototype.mining_speed * 60
end

-- Periodic checks (defend, flee, charting) run for each worker on its own tick of the period,
-- spread by its unit number, so a thousand workers never all search on the same tick.
local function phase(w)
  local p = w.phase
  if not p then
    p = w.entity.unit_number or 0
    w.phase = p
  end
  return p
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
  w.crafts = nil
end

local function entity_at(w, x, y)
  local e = w.entity
  for _, found in pairs(e.surface.find_entities_filtered{position = {x, y}, force = e.force}) do
    if found.type ~= "character" then return found end
  end
end

-- Hand item stacks to the worker; what does not fit is laid at its feet.
local function hand(w, stacks)
  local e = w.entity
  for _, stack in pairs(stacks) do
    local moved = e.insert(stack)
    if moved < stack.count then
      e.surface.spill_item_stack{position = e.position,
        stack = {name = stack.name, count = stack.count - moved, quality = stack.quality}}
    end
  end
end

-- Give a machine its recipe. The worker takes what the old recipe leaves behind: the
-- finished products and the ingredients the game hands back.
local function set_recipe(w, machine, recipe)
  local now = machine.get_recipe()
  if now and now.name == recipe then return end
  local output = machine.get_output_inventory()
  if output then
    hand(w, output.get_contents())
    output.clear()
  end
  hand(w, machine.set_recipe(recipe))
end

-- Background crafting (craft with bg): is something still being made or waiting its turn?
local function crafting(w)
  return w.crafts ~= nil or w.entity.crafting_queue_size > 0
end

-- Start the next background craft when the last one is finished. One recipe at a time, so
-- the crafting queue never takes finished items of the same kind as ingredients.
local function craft_on(w)
  local e = w.entity
  if not w.crafts or e.crafting_queue_size > 0 then return end
  local job = table.remove(w.crafts, 1)
  if not job then
    w.crafts = nil
  elseif (e.player or e).begin_crafting{recipe = job.recipe, count = job.count} == 0 then
    w.crafts = nil
    w.error = "craft: cannot craft " .. job.recipe
  end
end

local handlers = {}

-- The pathfinder counts other characters as obstacles (a character's collision layers are
-- is_object, player, train, and every character has them): a standing spot with workers on
-- it, or a worker that starts next to another, gets "no path" in the middle of open factory
-- floor (2026-12-19: 73 workers stood with "no path" to the return chests). A "no path" answer
-- is therefore asked again once with this mask, which every building, tree, rock, cliff, water
-- and the map edge have (is_lower_object, doodad) and no character, car or train has. It is
-- stricter elsewhere (rails, pipe-to-ground count as walls), so it is only the second opinion.
local LOOSE = {layers = {is_lower_object = true, doodad = true}, consider_tile_transitions = true}

local FAR_PATH = 64      -- tiles: beyond this a path is first asked at a coarser resolution
local COARSEST = -6      -- path_resolution_modifier: the coarsest asked before a walk gives up
local STRAIGHT = 10      -- tiles: only this close does a worker with no route head straight for the goal

-- Walking in file: a worker going from near where another worker started to near where that one
-- is going takes the other's route (from the point of it nearest to itself) instead of asking
-- the pathfinder again. Only the first of a group pays for the search, so the pathfinder's time
-- goes to finding good routes, not to the same route many times.
local SHARE_START = 12  -- tiles: starts this close count as the same place
local SHARE_GOAL = 6    -- tiles: goals this close count as the same place

local function shared_route(w, cmd)
  local here, goal = w.entity.position, {x = cmd.x, y = cmd.y}
  for name, other in pairs(state().workers) do
    local o = other.cmd
    if other ~= w and o and o.type == "walk" and o.route and o.from
        and dist(o.from, here) <= SHARE_START and dist(goal, {x = o.x, y = o.y}) <= SHARE_GOAL then
      local best, best_d = 1, math.huge
      for i, p in ipairs(o.route) do
        local d = dist(p, here)
        if d < best_d then best, best_d = i, d end
      end
      if best_d <= SHARE_START then
        local route = {}
        for i = best, #o.route do route[#route + 1] = o.route[i] end
        route[#route + 1] = goal
        return route
      end
    end
  end
end

local function request_path(w, cmd)
  local e = w.entity
  cmd.waypoints, cmd.index = nil, 1
  cmd.requests = (cmd.requests or 0) + 1
  if not cmd.shared_tried and not cmd.loose then
    cmd.shared_tried = true   -- once per walk: a re-plan after getting stuck asks the pathfinder
    local route = shared_route(w, cmd)
    if route then
      cmd.waypoints, cmd.route, cmd.from = route, route, e.position
      cmd.path_id = -1
      local st = state().path_stats
      if st then st.shared = (st.shared or 0) + 1 end
      return
    end
  end
  -- Far goals (across cliffs, lakes) run out of the pathfinder's steps at full resolution and
  -- come back "no path": they are asked at a coarser resolution (cmd.res, made coarser after
  -- each "no path"), with a wider body so the coarse route keeps off cliff corners.
  if cmd.res == nil then
    cmd.res = dist(e.position, {x = cmd.x, y = cmd.y}) > FAR_PATH and -2 or 0
  end
  local box = e.prototype.collision_box
  if cmd.res < 0 then box = {{-0.45, -0.45}, {0.45, 0.45}} end
  cmd.path_id = e.surface.request_path{
    bounding_box = box,
    collision_mask = cmd.loose and LOOSE or e.prototype.collision_mask,
    start = e.position,
    goal = {x = cmd.x, y = cmd.y},
    force = e.force,
    radius = cmd.radius or 0.5,
    entity_to_ignore = e,
    path_resolution_modifier = cmd.res,
    pathfind_flags = {prefer_straight_paths = true, cache = false},
  }
  local s = state()
  s.paths[cmd.path_id] = w.name
  -- Counts for bin/perf: requests asked, and the answers (path, busy, none) in on_script_path_request_finished.
  s.path_stats = s.path_stats or {asked = 0, path = 0, busy = 0, none = 0}
  s.path_stats.asked = s.path_stats.asked + 1
end

-- The neutral, minable thing (tree, rock, wreckage) a worker is pressed against on its way
-- to `target`, if any. A bounded search of 1.5 tiles around the worker.
local function obstacle(e, target)
  local d = dist(e.position, target)
  if d == 0 then return end
  local ahead = {x = e.position.x + (target.x - e.position.x) / d * 0.6,
                 y = e.position.y + (target.y - e.position.y) / d * 0.6}
  local best, best_d
  for _, o in pairs(e.surface.find_entities_filtered{
      position = e.position, radius = 1.5, force = "neutral",
      type = {"tree", "simple-entity", "simple-entity-with-owner"}}) do
    if o.prototype.mineable_properties.minable then
      local b = o.bounding_box
      local nx = math.max(b.left_top.x, math.min(ahead.x, b.right_bottom.x))
      local ny = math.max(b.left_top.y, math.min(ahead.y, b.right_bottom.y))
      local gap = dist(ahead, {x = nx, y = ny})
      if gap < 0.5 and (not best or gap < best_d) then best, best_d = o, gap end
    end
  end
  return best
end

handlers.walk = function(w, cmd)
  local e = w.entity
  local pos = e.position -- read once: each read of a position makes a new table
  local goal = {x = cmd.x, y = cmd.y}
  if dist(pos, goal) <= (cmd.radius or 0.5) + 0.4 then
    stop(w)
    return done(w)
  end
  if cmd.clearing then
    local wild = cmd.clearing
    if wild.valid then
      cmd.progress = cmd.progress + 1
      cmd.needed = cmd.needed or mining_ticks(e, wild, 1)
      if cmd.progress < cmd.needed then return end
      w.cleared = (w.cleared or 0) + 1
      e.mine_entity(wild, true)
    end
    cmd.clearing, cmd.needed = nil, nil
    return request_path(w, cmd)
  end
  if (cmd.nopath or 0) >= 3 then
    stop(w)
    return fail(w, string.format("no path to %.0f,%.0f", cmd.x, cmd.y))
  end
  if not cmd.path_id then
    if cmd.ask_at and game.tick < cmd.ask_at then return end
    stop(w)
    request_path(w, cmd)
  end
  if not cmd.waypoints then return end -- the pathfinder has not answered yet

  local target = cmd.waypoints[cmd.index]
  while target and dist(pos, target) < 0.4 do
    cmd.index = cmd.index + 1
    target = cmd.waypoints[cmd.index]
  end
  if not target then
    stop(w)
    -- The last waypoint of a coarse route can lie tiles short of the goal: not there yet, so
    -- ask again from here (a store or take after this walk would fail "too far").
    if dist(e.position, goal) > (cmd.radius or 0.5) + 0.4 and (cmd.requests or 0) < 15 then
      cmd.res = math.min(0, (cmd.res or 0) + 2)
      return request_path(w, cmd)
    end
    return done(w)
  end

  -- Re-plan when a second passes without getting closer to the next waypoint (something was
  -- built in the way, or a belt carries us back); give up after a few tries.
  local d = dist(pos, target)
  if not cmd.mark or cmd.mark_index ~= cmd.index or d < cmd.mark - 0.5 then
    cmd.mark, cmd.mark_index, cmd.ticks = d, cmd.index, 0
  else
    cmd.ticks = cmd.ticks + 1
    if cmd.ticks > 60 then
      -- The unit pathfinder routes THROUGH things of other forces (trees, rocks, the crash
      -- site's wreckage): a biter would chew them up. A worker does what a player does and
      -- mines the one it stands against, then walks on.
      local wild = obstacle(e, target)
      if wild then
        stop(w)
        cmd.clearing, cmd.progress, cmd.mark, cmd.needed = wild, 0, nil, nil
        return
      end
      if (cmd.requests or 0) >= 15 then
        stop(w)
        return fail(w, "blocked")
      end
      cmd.mark = nil
      return request_path(w, cmd)
    end
  end

  local angle = math.atan2(target.y - pos.y, target.x - pos.x)
  local octant = math.floor((angle + math.pi / 8) / (math.pi / 4)) % 8
  local direction = (4 + octant * 2) % 16
  -- A character without a player keeps walking until told otherwise (tried 2026-12-19: 7.7
  -- tiles in 65 ticks from one order), and setting the state costs about five times reading it,
  -- so it is set only when it changes.
  local now = e.walking_state
  if not now.walking or now.direction ~= direction then
    e.walking_state = {walking = true, direction = direction}
  end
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
      radius = (cmd.entity_type and e.reach_distance or e.resource_reach_distance) - 0.3,
    }
    if #found == 0 then return fail(w, "nothing to mine in reach") end
    target = e.surface.get_closest(e.position, found)
    cmd.target, cmd.progress, cmd.needed = target, 0, nil
  end
  -- A character without a player cannot hold the mine button, so do the same work by
  -- hand: spend the time the mining would take, then collect the result.
  e.mining_state = {mining = true, position = target.position}
  cmd.needed = cmd.needed or mining_ticks(e, target)
  cmd.progress = cmd.progress + 1
  if cmd.progress >= cmd.needed then
    e.mine_entity(target, false)
    cmd.target = nil
  end
end

handlers.craft = function(w, cmd)
  local e = w.entity
  if cmd.bg then
    w.crafts = w.crafts or {}
    table.insert(w.crafts, {recipe = cmd.recipe, count = cmd.count})
    done(w)
  elseif not cmd.started then
    -- Research triggers only count crafts made by a player, so craft as one when we can.
    local queued = (e.player or e).begin_crafting{recipe = cmd.recipe, count = cmd.count}
    if queued == 0 then return fail(w, "cannot craft " .. cmd.recipe) end
    cmd.started = true
  elseif e.crafting_queue_size == 0 then
    done(w)
  end
end

local OPPOSITE = {north = "south", south = "north", east = "west", west = "east"}
local VECTOR = {north = {0, -1}, south = {0, 1}, east = {1, 0}, west = {-1, 0}}

-- Step aside: a crew worker standing where another must build walks away from that spot for
-- ASIDE_TICKS (about 9 tiles at running speed, more than the largest building's half-width),
-- then carries on with its own command from there.
local ASIDE_TICKS = 60

local function make_way(passers, position, builder)
  local s = state()
  local by_unit = {}
  for name, other in pairs(s.workers) do
    if other.entity and other.entity.valid and other ~= builder then by_unit[other.entity.unit_number] = other end
  end
  for _, c in pairs(passers) do
    local other = c.valid and not c.player and by_unit[c.unit_number]
    if other then
      local dx, dy = c.position.x - position.x, c.position.y - position.y
      local dir
      if math.abs(dx) >= math.abs(dy) then dir = (dx >= 0) and "east" or "west"
      else dir = (dy >= 0) and "south" or "north" end
      other.aside = {dir = dir, untill = game.tick + ASIDE_TICKS}
    end
  end
end

handlers.place = function(w, cmd)
  local e = w.entity
  local position = {x = cmd.x, y = cmd.y}
  local direction = defines.direction[cmd.dir or "north"]
  local result = prototypes.item[cmd.item] and prototypes.item[cmd.item].place_result
  local name = result and result.name or cmd.item
  if e.get_item_count(cmd.item) < 1 then
    if crafting(w) then return end
    return fail(w, "no " .. cmd.item)
  end
  if dist(e.position, position) > e.build_distance then return fail(w, "too far") end
  -- upgrade: the lower tier standing here is fast-replaced. It keeps its contents and recipe
  -- (and its direction, unless the command names one); the old piece comes into the inventory.
  local old = cmd.upgrade and entity_at(w, cmd.x, cmd.y)
  if old and old.name == name then return done(w) end -- somebody else did it
  if old and not cmd.dir then direction = old.direction end
  -- Ghosts (left where something was destroyed) are filled or cleared, as a player does:
  -- a ghost of this very entity is built with the item in hand; any other ghost in the way is
  -- cancelled. A ghost never blocks a build (2026-12-19: four ghosts held coal-nw-1's engines).
  if not old then
    local b = prototypes.entity[name].collision_box
    for _, g in pairs(e.surface.find_entities_filtered{type = "entity-ghost", area = {
        {position.x + b.left_top.x, position.y + b.left_top.y}, {position.x + b.right_bottom.x, position.y + b.right_bottom.y}}}) do
      if g.valid and g.ghost_name == name and g.position.x == position.x and g.position.y == position.y then
        local _, revived = g.revive{raise_revive = true}
        if revived then
          e.remove_item{name = cmd.item, count = 1}
          if cmd.recipe and revived.type == "assembling-machine" then set_recipe(w, revived, cmd.recipe) end
          return done(w)
        end
      elseif g.valid then
        g.destroy()
      end
    end
  end
  if not old and not e.surface.can_place_entity{name = name, position = position, direction = direction, force = e.force} then
    -- Another worker passing by may be standing on the spot: give it a few seconds.
    local passer = e.surface.find_entities_filtered{type = "character", position = position, radius = 2.5}
    cmd.waited = (cmd.waited or 0) + 1
    -- A worker that stands still (a fighter at its post, a worker waiting) never moves on by
    -- itself: ask every crew worker on the spot to step aside, so a build can never be held
    -- forever by someone standing on it. Real players are not moved.
    if #passer > 0 and cmd.waited % 30 == 1 then make_way(passer, position, w) end
    if #passer > 0 and cmd.waited < 600 then return end
    -- Items lying on the spot: pick them up and try again.
    local b = prototypes.entity[name].collision_box
    local litter = e.surface.find_entities_filtered{type = "item-entity", area = {
      {position.x + b.left_top.x, position.y + b.left_top.y}, {position.x + b.right_bottom.x, position.y + b.right_bottom.y}}}
    if #litter > 0 and cmd.waited < 600 then
      for _, item in pairs(litter) do e.mine_entity(item, true) end
      -- Try again in this same tick: an inserter that drops onto the spot (a turret's ammo
      -- feeder) would lay the next item down before the next tick.
      if not e.surface.can_place_entity{name = name, position = position, direction = direction, force = e.force} then return end
    else
      return fail(w, "blocked at " .. cmd.x .. "," .. cmd.y)
    end
  end
  local built = e.surface.create_entity{
    name = name, position = position, direction = direction, force = e.force, raise_built = true,
    type = cmd.ug, -- underground belts: "input" or "output"
    fast_replace = old ~= nil, character = old and e or nil,
  }
  if not built then return fail(w, "cannot build " .. name .. " at " .. cmd.x .. "," .. cmd.y) end
  e.remove_item{name = cmd.item, count = 1}
  if cmd.recipe and built.type == "assembling-machine" then set_recipe(w, built, cmd.recipe) end
  -- bar {slots}: a chest that an inserter fills takes only this many stacks.
  if cmd.bar and built.type == "container" then built.get_inventory(defines.inventory.chest).set_bar(cmd.bar + 1) end
  -- drop {side}: turn an inserter so that it drops toward that side, whatever the
  -- direction convention of this game version is.
  if cmd.drop and built.type == "inserter" then
    local v = VECTOR[cmd.drop]
    local function right()
      local dx, dy = built.drop_position.x - built.position.x, built.drop_position.y - built.position.y
      return dx * v[1] + dy * v[2] > 0
    end
    if not right() then built.direction = defines.direction[OPPOSITE[cmd.drop]] end
    if not right() then built.direction = defines.direction[cmd.drop] end
  end
  done(w)
end

-- Cut down the tree or break the rock at x,y, taking the time a player would.
handlers.fell = function(w, cmd)
  local e = w.entity
  local target = cmd.target
  if not (target and target.valid) then
    if cmd.progress then return done(w) end -- somebody else got it
    target = e.surface.find_entities_filtered{type = {"tree", "simple-entity", "simple-entity-with-owner"}, force = "neutral", position = {cmd.x, cmd.y}, radius = 0.6}[1]
    if not target then return done(w) end
    cmd.target, cmd.progress, cmd.needed = target, 0, nil
  end
  if dist(e.position, target.position) > e.reach_distance then return fail(w, "too far") end
  cmd.progress = cmd.progress + 1
  cmd.needed = cmd.needed or mining_ticks(e, target, 1)
  if cmd.progress >= cmd.needed then
    e.mine_entity(target, true)
    done(w)
  end
end

-- Set a building that already stands right: a belt laid the wrong way round, a machine
-- with another recipe.
handlers.rotate = function(w, cmd)
  local target = entity_at(w, cmd.x, cmd.y)
  if not target then return fail(w, "no entity") end
  if not w.entity.can_reach_entity(target) then return fail(w, "too far") end
  if cmd.dir then target.direction = defines.direction[cmd.dir] end
  if cmd.recipe then set_recipe(w, target, cmd.recipe) end
  done(w)
end

-- Mend the entity at x,y: every tick the repair pack gives its speed in health and wears
-- by as much.
handlers.repair = function(w, cmd)
  local e = w.entity
  local target = entity_at(w, cmd.x, cmd.y)
  if not (target and target.health) or target.health >= target.max_health then return done(w) end
  if not e.can_reach_entity(target) then return fail(w, "too far") end
  local pack = e.get_main_inventory().find_item_stack("repair-pack")
  if not pack then return fail(w, "no repair-pack") end
  local amount = math.min(pack.prototype.speed, target.max_health - target.health)
  target.health = target.health + amount
  pack.drain_durability(amount)
end

-- Mine one of our own buildings back into the inventory, taking the time a player would.
handlers.unbuild = function(w, cmd)
  local e = w.entity
  local target = cmd.target
  if not (target and target.valid) then
    target = entity_at(w, cmd.x, cmd.y)
    if cmd.name and target and target.name ~= cmd.name then target = nil end
    if not target then return done(w) end -- already gone
    if not target.minable then return fail(w, "cannot mine " .. target.name) end
    cmd.target, cmd.progress, cmd.needed = target, 0, nil
  end
  if not e.can_reach_entity(target) then return fail(w, "too far") end
  cmd.progress = cmd.progress + 1
  cmd.needed = cmd.needed or mining_ticks(e, target)
  if cmd.progress >= cmd.needed then
    if not e.mine_entity(target, false) then return fail(w, "inventory full") end
    done(w)
  end
end

-- Pick up items lying on the ground around x,y.
handlers.pickup = function(w, cmd)
  local e = w.entity
  for _, found in pairs(e.surface.find_entities_filtered{
    type = "item-entity", position = {cmd.x, cmd.y}, radius = cmd.radius or 1,
  }) do
    if e.can_reach_entity(found) then e.mine_entity(found, false) end
  end
  done(w)
end

handlers.put = function(w, cmd)
  local e = w.entity
  local target = entity_at(w, cmd.x, cmd.y)
  if not target then return fail(w, "no entity") end
  if not e.can_reach_entity(target) then return fail(w, "too far") end
  if e.get_item_count(cmd.item) < cmd.count and crafting(w) then return end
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
      if not cmd.item or cmd.item == stack.name then
        local moved = e.insert{name = stack.name, count = math.min(stack.count, cmd.count or stack.count)}
        if moved > 0 then inventory.remove{name = stack.name, count = moved} end
      end
    end
  end
  if cmd.item and cmd.count and cmd.need and e.get_item_count(cmd.item) < cmd.count then
    return fail(w, "not enough " .. cmd.item)
  end
  done(w)
end

handlers.store = function(w, cmd)
  local e = w.entity
  local target = entity_at(w, cmd.x, cmd.y)
  if not target and cmd.skip then return done(w) end -- a chest that is not built yet
  if not target then return fail(w, "no entity") end
  if not e.can_reach_entity(target) then return fail(w, "too far") end
  if crafting(w) then return end -- the items being made are handed in too
  for _, stack in pairs(e.get_main_inventory().get_contents()) do
    if not cmd.item or cmd.item == stack.name then
      local moved = target.can_insert{name = stack.name} and target.insert{name = stack.name, count = stack.count} or 0
      if moved > 0 then e.remove_item{name = stack.name, count = moved} end
    end
  end
  done(w)
end

handlers.give = function(w, cmd)
  local e = w.entity
  local other = state().workers[cmd.to]
  if not (other and other.entity.valid) then return fail(w, "no worker " .. tostring(cmd.to)) end
  if dist(other.entity.position, e.position) > 10 then return fail(w, "too far") end
  local count = math.min(cmd.count or 100000, e.get_item_count(cmd.item))
  if count > 0 then
    local moved = other.entity.insert{name = cmd.item, count = count}
    if moved > 0 then e.remove_item{name = cmd.item, count = moved} end
  end
  done(w)
end

-- Shared by feed and collect: visit the best machine around x,y, walking there if needed.
local function visit(w, cmd, score, act)
  local e = w.entity
  cmd.skip = cmd.skip or {}
  local best, best_score
  for _, machine in pairs(e.surface.find_entities_filtered{
    force = e.force, position = {cmd.x, cmd.y}, radius = cmd.radius or 20, name = cmd.entity,
  }) do
    if not cmd.skip[machine.unit_number] then
      local value = score(machine)
      if value then
        value = value * 1000 + dist(machine.position, e.position)
        if not best or value < best_score then best, best_score = machine, value end
      end
    end
  end
  if not best then return done(w) end
  if e.can_reach_entity(best) then
    if not act(best) then cmd.skip[best.unit_number] = true end
  else
    table.insert(w.queue, 1, cmd)
    w.cmd = {type = "walk", x = best.position.x, y = best.position.y, radius = 2}
  end
end

-- Whether a machine runs (or last ran) the recipe: an idle furnace keeps its last one.
local function smelts(machine, recipe)
  local ok, r = pcall(machine.get_recipe)
  if ok and r then return r.name == recipe end
  local ok2, p = pcall(function() return machine.previous_recipe end)
  if ok2 and p then
    local n = p.name
    if type(n) ~= "string" then n = n and n.name end
    return n == recipe
  end
  return false
end

handlers.feed = function(w, cmd)
  local e = w.entity
  if e.get_item_count(cmd.item) == 0 then return done(w) end
  visit(w, cmd, function(machine)
    if not machine.can_insert{name = cmd.item} then return end -- a furnace on another ore, a full one
    if cmd.recipe and not smelts(machine, cmd.recipe) then return end -- an idle copper furnace takes no iron ore
    local held = machine.get_item_count(cmd.item)
    if held < (cmd.max or 20) then return held end -- emptiest first
  end, function(machine)
    local count = math.min(cmd.give or 10, e.get_item_count(cmd.item))
    local moved = machine.insert{name = cmd.item, count = count}
    if moved > 0 then e.remove_item{name = cmd.item, count = moved} end
    return moved > 0
  end)
end

handlers.collect = function(w, cmd)
  local e = w.entity
  visit(w, cmd, function(machine)
    local output = machine.get_output_inventory()
    if output and output.get_item_count() >= (cmd.min or 1) then return 0 end -- nearest first
  end, function(machine)
    local output = machine.get_output_inventory()
    for _, stack in pairs(output.get_contents()) do
      local moved = e.insert{name = stack.name, count = stack.count}
      if moved > 0 then output.remove{name = stack.name, count = moved} end
    end
    return false -- one visit per machine per round
  end)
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

handlers.loot = function(w)
  local e = w.entity
  for _, corpse in pairs(e.surface.find_entities_filtered{
    type = "character-corpse", position = e.position, radius = e.reach_distance - 1,
  }) do
    e.mine_entity(corpse, true)
  end
  done(w)
end

handlers.leave = function(w, cmd)
  local e = w.entity
  if e.player then return done(w) end
  if crafting(w) then return end
  -- Whoever sends a worker away has it store its items first; a worker that still carries
  -- something stays, so nothing is ever thrown on the ground.
  if not cmd.force and not e.get_main_inventory().is_empty() then return fail(w, "still carrying items") end
  if w.label then w.label.destroy() end
  e.destroy()
  state().workers[w.name] = nil
end

handlers.arm = function(w)
  local e = w.entity
  local main = e.get_main_inventory()
  local slots = {
    gun = e.get_inventory(defines.inventory.character_guns),
    ammo = e.get_inventory(defines.inventory.character_ammo),
  }
  for _, stack in pairs(main.get_contents()) do
    local slot = slots[prototypes.item[stack.name].type]
    if slot then
      local moved = slot.insert{name = stack.name, count = stack.count}
      if moved > 0 then main.remove{name = stack.name, count = moved} end
    end
  end
  done(w)
end

local function defend(w, tick)
  local e = w.entity
  if (tick + phase(w)) % 10 == 0 then
    w.enemy = nil
    local ammo = e.get_inventory(defines.inventory.character_ammo)
    if ammo and not ammo.is_empty() then
      w.enemy = e.surface.find_nearest_enemy{position = e.position, max_distance = 16, force = e.force}
    end
  end
  local enemy = w.enemy
  if enemy and enemy.valid then
    e.shooting_state = {state = defines.shooting.shooting_enemies, position = enemy.position}
  end
end

-- An unarmed worker that sees an enemy drops what it is doing and runs to the nearest
-- gun turret (or straight away from the enemy), then picks the job back up.
-- The nearest gun turret within 150 tiles. A search over 150 tiles of factory costs about
-- 0.6 ms, so the near rings are searched first: the nearest turret in a ring that has any is
-- the nearest of all.
local HAVEN_RINGS = {150 / 6, 150 / 2, 150}
local function nearest_turret(e)
  for _, radius in ipairs(HAVEN_RINGS) do
    local turrets = e.surface.find_entities_filtered{name = "gun-turret", force = e.force, position = e.position, radius = radius}
    if #turrets > 0 then return e.surface.get_closest(e.position, turrets) end
  end
end

local function flee(w, tick)
  -- Cheap tests first: this runs for every worker on every tick.
  if (tick + phase(w)) % 20 ~= 0 then return end
  if w.cmd and w.cmd.fleeing then return end
  -- A scout never runs back: fleeing leads the pack that follows it to the turrets and the
  -- factory behind them. It walks on along its route and is lost if they catch it.
  if w.brave then return end
  local e = w.entity
  if e.player then return end
  local ammo = e.get_inventory(defines.inventory.character_ammo)
  if ammo and not ammo.is_empty() then return end
  local enemy = e.surface.find_nearest_enemy{position = e.position, max_distance = 18, force = e.force}
  if not enemy then return end
  local goal
  local turret = nearest_turret(e)
  if turret then
    goal = turret.position
  else
    local dx, dy = e.position.x - enemy.position.x, e.position.y - enemy.position.y
    local length = math.max(0.1, math.sqrt(dx * dx + dy * dy))
    goal = {x = e.position.x + dx / length * 30, y = e.position.y + dy / length * 30}
  end
  if w.cmd then
    w.cmd.path_id, w.cmd.waypoints, w.cmd.requests, w.cmd.target = nil, nil, nil, nil
    table.insert(w.queue, 1, w.cmd)
  end
  w.cmd = {type = "walk", x = goal.x, y = goal.y, radius = 3, fleeing = true}
  w.fled = (w.fled or 0) + 1
end

-- brave {}: this worker does not flee from enemies any more (scouts; see flee).
handlers.brave = function(w)
  w.brave = true
  done(w)
end

handlers.wait = function(w, cmd)
  cmd.left = (cmd.left or cmd.ticks) - 1
  if cmd.left <= 0 then done(w) end
end

-- A character with a player charts the ground around it; one driven by script does not.
-- The user allows making up for that (and only that): every 3 seconds a worker charts the 3
-- chunks around itself, as a walking player would. Nothing is charted elsewhere. A worker that
-- is still in the chunk of its last charting charts again only every CHART_REFRESH periods
-- (charting the same chunks again only refreshes them, and a garrison of standing fighters did
-- that hundreds of times a minute).
local CHART_PERIOD = 180
local CHART_REFRESH = 10

local function chart(w, tick)
  local e = w.entity
  w.chart_at = w.chart_at or (tick + phase(w) % CHART_PERIOD)
  if tick < w.chart_at then return end
  w.chart_at = tick + CHART_PERIOD
  if e.player then return end
  local q = e.position
  local chunk = math.floor(q.x / 32) .. ":" .. math.floor(q.y / 32)
  if chunk == w.chart_chunk and tick < (w.charted_at or 0) + CHART_PERIOD * CHART_REFRESH then return end
  w.chart_chunk, w.charted_at = chunk, tick
  e.force.chart(e.surface, {{q.x - 48, q.y - 48}, {q.x + 48, q.y + 48}})
end

local function step(s, name, w, tick)
  -- "overhead": nothing but the timing itself (and the loop step); bin/perf takes it off the rest.
  if perf then lap("overhead") end
  if not (w.entity and w.entity.valid) then
    s.workers[name] = nil
    return
  end
  chart(w, tick)
  if perf then lap("chart") end
  if w.aside then -- asked to make way for a build (make_way): walk off the spot first
    if tick < w.aside.untill then
      w.entity.walking_state = {walking = true, direction = defines.direction[w.aside.dir]}
      return
    end
    w.aside = nil
    stop(w)
  end
  defend(w, tick)
  if perf then lap("defend") end
  flee(w, tick)
  if perf then lap("flee") end
  if not w.cmd and #w.queue == 0 and w.loop then w.queue = helpers.json_to_table(w.loop) end
  if not w.cmd and #w.queue > 0 then w.cmd = table.remove(w.queue, 1) end
  craft_on(w)
  if w.cmd then
    -- spent: ticks per kind of command, to see where a worker's time goes.
    local kind = w.cmd.type
    w.spent = w.spent or {}
    w.spent[kind] = (w.spent[kind] or 0) + 1
    if perf then lap("queue") end
    handlers[kind](w, w.cmd)
    if perf then lap("cmd " .. kind) end
  elseif w.follow then
    local leader = s.workers[w.follow]
    if leader and leader.entity.valid and dist(leader.entity.position, w.entity.position) > 6 then
      local p = leader.entity.position
      w.cmd = {type = "walk", x = p.x, y = p.y, radius = 3}
    end
    if perf then lap("follow") end
  end
end

M.on_tick = function()
  local s, tick = state(), game.tick
  if perf then
    perf.ticks = perf.ticks + 1
    perf.sp.reset()
  end
  for name, w in pairs(s.workers) do
    -- A script error in one worker's command must never take the server down (it did at
    -- 23:29 on 2026-12-19 and lost 19 minutes): that worker's work ends with the error, the
    -- rest go on, and the error is kept for the director's log (s.lua_errors).
    local ok, err = pcall(step, s, name, w, tick)
    if not ok then
      w.cmd, w.queue, w.loop = nil, {}, nil
      w.error = "lua: " .. tostring(err)
      if w.entity and w.entity.valid then w.entity.walking_state = {walking = false, direction = defines.direction.north} end
      s.lua_errors = s.lua_errors or {}
      if #s.lua_errors < 20 then table.insert(s.lua_errors, {tick = tick, name = name, error = tostring(err)}) end
    end
  end
  if perf then lap("loop") end
end

-- bin/perf: time each part of the tick until perf_report; then print the sums and stop.
M.perf_start = function()
  perf = {sp = helpers.create_profiler(true), acc = {}, calls = {}, ticks = 0, from = game.tick}
  return "ok"
end

M.perf_report = function()
  if not perf then return "off" end
  for key, p in pairs(perf.acc) do rcon.print({"", "crewpart ", key, " ", perf.calls[key], " ", p}) end
  rcon.print("crewticks " .. perf.ticks)
  perf = nil
  return "ok"
end

M.events = {
  [defines.events.on_script_path_request_finished] = function(event)
    local s = state()
    local w = s.workers[s.paths[event.id] or ""]
    s.paths[event.id] = nil
    if not (w and w.cmd and w.cmd.path_id == event.id and w.entity and w.entity.valid) then return end
    local cmd = w.cmd
    local stats = s.path_stats
    if stats then
      local kind = event.path and "path" or (event.try_again_later and "busy" or "none")
      stats[kind] = stats[kind] + 1
    end
    if not event.path and not event.try_again_later and (cmd.res or 0) > COARSEST and w.entity.valid then
      -- Cliffs or a lake between here and there: the search ran out of steps. Ask coarser.
      cmd.res = (cmd.res or 0) - 2
      return request_path(w, cmd)
    end
    if not event.path and not event.try_again_later and w.entity.valid and not cmd.fine then
      -- A worker that walked straight at a goal (no route yet) can slip through the 0.6-tile gap
      -- between two furnaces into a pocket closed by inserters (2026-12-19: workers stood for
      -- good inside furnace rows and between return chests). At whole-tile resolution there is
      -- no way out of such a pocket; at a quarter tile there is the way it came in. Asked once.
      cmd.fine = true
      cmd.res = 2
      w.path_note = string.format("no path to %.1f,%.1f, asking at a finer resolution", cmd.x, cmd.y)
      return request_path(w, cmd)
    end
    if not event.path and not event.try_again_later and not cmd.loose and w.entity.valid then
      -- Perhaps only other workers are in the way (see LOOSE): ask again without them.
      cmd.loose = true
      w.path_note = string.format("no path to %.1f,%.1f, asking past the workers", cmd.x, cmd.y)
      return request_path(w, cmd)
    end
    cmd.waypoints, cmd.index = {}, 1
    w.path_note = (event.path and (#event.path .. " points") or (event.try_again_later and "busy" or "no path"))
      .. string.format(" to %.1f,%.1f", cmd.x, cmd.y) .. (cmd.loose and " (past workers)" or "")
    cmd.loose = nil   -- the next request (a re-plan) asks the plain way first again
    if event.path then
      cmd.nopath = 0
      for _, point in ipairs(event.path) do table.insert(cmd.waypoints, point.position) end
      cmd.route, cmd.from = {}, w.entity.position   -- for workers who walk the same way (shared_route)
      for i, p in ipairs(cmd.waypoints) do cmd.route[i] = p end
    elseif not event.try_again_later then
      -- The pathfinder says there is no way (the goal lies in a lake, behind cliffs, inside a
      -- wall of buildings). Walking straight at it only presses the worker against the shore
      -- for good, so the walk fails after a third such answer and the caller decides.
      cmd.nopath = (cmd.nopath or 0) + 1
    end
    if event.path then
      cmd.res = math.min(0, (cmd.res or 0) + 2)   -- the next re-plan (from nearer) asks finer again
    end
    -- No route (busy, or "no path" even at the coarsest): only a goal a few steps away is walked
    -- at straight; a far one would press the worker against the cliff or shore for good, so it
    -- asks again on the next step (busy) or counts towards giving up (no path).
    if event.path or dist(w.entity.position, {x = cmd.x, y = cmd.y}) <= STRAIGHT then
      table.insert(cmd.waypoints, {x = cmd.x, y = cmd.y})
    else
      -- No route to a far goal: ask again from the start (finest first) on the next step.
      -- cmd.nopath counts the full rounds that came back empty; the walk fails after three.
      if not event.try_again_later then cmd.res = nil end
      cmd.waypoints, cmd.path_id = nil, nil
      -- Ask again only after a while: asking every tick while the pathfinder is busy floods it
      -- (2026-12-20: 3.8 million requests, UPS 49). Busy waits longer the more it repeats.
      cmd.busy = event.try_again_later and math.min((cmd.busy or 0) + 1, 6) or 0
      cmd.ask_at = game.tick + 30 * (2 ^ cmd.busy)
    end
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
  -- A player's character is only unregistered (in remote view it has no `player`).
  if w.entity.valid and not w.entity.player and not w.entity.associated_player then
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
    w.queue, w.cmd, w.crafts = {}, nil, nil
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

-- Enemy units close to anything we own, as {x, y, count} clusters on a 32-tile grid.
-- `boxes` is JSON [[x1, y1, x2, y2], ...]: the only ground that is searched (the director
-- sends the cells around our buildings). Without it, 150 tiles around each worker and the
-- starting area are searched. The whole surface never is: every nest on the map would count.
M.threats = function(boxes)
  local surface = game.surfaces[1]
  boxes = boxes and helpers.json_to_table(boxes)
  if not boxes or #boxes == 0 then
    boxes = {{-150, -150, 150, 150}}
    for _, w in pairs(state().workers) do
      if w.entity.valid then
        local p = w.entity.position
        boxes[#boxes + 1] = {p.x - 150, p.y - 150, p.x + 150, p.y + 150}
      end
    end
  end
  local cells, seen = {}, {}
  for _, b in ipairs(boxes) do
    for _, unit in pairs(surface.find_entities_filtered{force = "enemy", type = "unit", area = {{b[1], b[2]}, {b[3], b[4]}}}) do
      if not seen[unit.unit_number]
          and surface.count_entities_filtered{force = "player", position = unit.position, radius = 40, limit = 1} > 0 then
        seen[unit.unit_number] = true
        local key = math.floor(unit.position.x / 32) .. ":" .. math.floor(unit.position.y / 32)
        local cell = cells[key] or {x = 0, y = 0, count = 0}
        cell.x, cell.y, cell.count = cell.x + unit.position.x, cell.y + unit.position.y, cell.count + 1
        cells[key] = cell
      end
    end
  end
  local out = {}
  for _, cell in pairs(cells) do
    table.insert(out, {x = math.floor(cell.x / cell.count), y = math.floor(cell.y / cell.count), count = cell.count})
  end
  return helpers.table_to_json(out)
end

local function describe(w, want)
  local e = w.entity
  local out = {}
  if not want or want.x or want.y then
    local p = e.position
    out.x, out.y = math.floor(p.x * 10) / 10, math.floor(p.y * 10) / 10
  end
  if not want or want.items then
    local items = {}
    for _, stack in pairs(e.get_main_inventory().get_contents()) do items[stack.name] = stack.count end
    out.items = items
  end
  if not want or want.doing then out.doing = w.cmd and w.cmd.type or nil end
  if not want or want.queued then out.queued = #w.queue end
  if not want or want.error then out.error = w.error end
  if not want or want.job then out.job = w.loop and true or nil end
  if not want or want.spent then out.spent = w.spent end
  if not want or want.path then out.path = w.path_note end
  if not want or want.cleared then out.cleared = w.cleared end
  return out
end

-- Every worker with every field. With 275 workers this took 13 ms of one tick (most of it the
-- JSON of `spent` and `items`), and several tools ask every few seconds: a tool that needs less
-- asks status_of.
M.status = function()
  local out = {}
  for name, w in pairs(state().workers) do
    if w.entity and w.entity.valid then -- a worker killed since the last tick is left out (seen as missing)
      out[name] = describe(w)
    end
  end
  return helpers.table_to_json(out)
end

-- status_of(json): {names = [...]?, fields = ["x", "y", "doing", "queued", "error", "items", "job",
-- "spent", "path", "cleared"]?}: only those workers (all without names) and only those fields
-- (all without fields); x and y come together. The same shape as status otherwise.
M.status_of = function(json)
  local q = json and helpers.json_to_table(json) or {}
  local want
  if q.fields then
    want = {}
    for _, f in pairs(q.fields) do want[f] = true end
  end
  local workers, out = state().workers, {}
  if q.names then
    for _, name in pairs(q.names) do
      local w = workers[name]
      if w and w.entity and w.entity.valid then out[name] = describe(w, want) end
    end
  else
    for name, w in pairs(workers) do
      if w.entity and w.entity.valid then out[name] = describe(w, want) end
    end
  end
  return helpers.table_to_json(out)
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
if M.on_tick then M.on_tick = crash_guard("crew", "on_tick", M.on_tick) end
if M.events then
  local names = {}
  for name, id in pairs(defines.events) do names[id] = name end
  for id, fn in pairs(M.events) do M.events[id] = crash_guard("crew", names[id] or tostring(id), fn) end
end

return M
