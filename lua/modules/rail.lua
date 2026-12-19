-- Rail: rails, signals, train stops, rolling stock and schedules, built by the crew.
--
-- crew.lua knows nothing of this module. A rail job rides in a crew `wait` command:
--   {type = "wait", ticks = 600, rail = {op = "place", ...}}
-- crew starts the wait; this module (ticking after crew) sees `rail` on the worker's current
-- command, does the job and ends the wait. Without this module the worker just waits and moves on.
--
--   place    {item, entity?, x, y, dir?, station?}   build from the worker's inventory, in reach.
--            `entity` names the piece when the item places several (rail: straight-rail,
--            curved-rail-a, curved-rail-b, half-diagonal-rail; they cost 1, 3, 3, 2 rails).
--            `dir` is one of the 16 direction names. Signals and train stops must stand by a
--            rail (the game's manual build check); rolling stock takes dir as its heading and
--            couples to its neighbours; `station` names a train stop.
--   put      {x, y, item, count}                     fuel (or cargo) into the rolling stock at x,y
--   name     {x, y, station}                         rename the train stop at x,y
--   schedule {x, y, home?, records, manual?}         give the train of the rolling stock at x,y (or,
--            when it has left, a train that calls at station `home`) its schedule and start it,
--            once all its stations stand and nobody else is at work along the line
--
-- Read-only remote functions (bin/rail, agent/rail.py): survey(json), verify(json), trains(json).
local M = {}

local ROLLING = {locomotive = true, ["cargo-wagon"] = true, ["fluid-wagon"] = true, ["artillery-wagon"] = true}
local BY_RAIL = {["rail-signal"] = true, ["rail-chain-signal"] = true, ["train-stop"] = true}
local RAIL = {["straight-rail"] = true, ["curved-rail-a"] = true, ["curved-rail-b"] = true, ["half-diagonal-rail"] = true}
local HEADING = {north = 0, east = 0.25, south = 0.5, west = 0.75}
local WAIT_FOR_RAIL = 1800 -- ticks a signal, stop or carriage waits for another worker to lay its rail

local function dist(a, b)
  local dx, dy = a.x - b.x, a.y - b.y
  return math.sqrt(dx * dx + dy * dy)
end

-- The entity prototype a plan entity stands for, and how many of the item it costs.
local function proto_of(ent)
  local item = prototypes.item[ent.item]
  if not item then return nil, "no such item: " .. tostring(ent.item) end
  local proto = ent.entity and prototypes.entity[ent.entity] or item.place_result
  if not proto then return nil, "not a placeable item: " .. ent.item end
  for _, stack in pairs(proto.items_to_place_this or {}) do
    if stack.name == ent.item then return proto, stack.count end
  end
  return nil, ent.item .. " does not place " .. proto.name
end

-- The planned entity standing exactly where the plan puts it (rolling stock: within half a tile).
local function standing(s, proto, ent)
  local dir = defines.direction[ent.dir or "north"]
  for _, e in pairs(s.find_entities_filtered{name = proto.name, position = {ent.x, ent.y}, radius = 3, force = "player"}) do
    local dx, dy = math.abs(e.position.x - ent.x), math.abs(e.position.y - ent.y)
    if ROLLING[proto.type] then
      if dx < 0.5 and dy < 0.5 then return e end
    elseif dx < 0.01 and dy < 0.01 and e.direction == dir then
      return e
    end
  end
end

-- The trains whose schedule names the station `home` (whether or not that stop is built yet).
local function trains_of(s, home)
  local out = {}
  for _, train in pairs(game.train_manager.get_trains{surface = s, force = "player"}) do
    for _, rec in pairs(train.schedule and train.schedule.records or {}) do
      if rec.station == home then
        out[#out + 1] = train
        break
      end
    end
  end
  return out
end

-- Rolling stock moves: a carriage also counts as standing when the trains that call at its
-- `home` station hold enough carriages of its kind. Returns {entity name -> count}.
local function fleet(s, home, cache)
  if cache[home] then return cache[home] end
  local counts = {}
  for _, train in pairs(trains_of(s, home)) do
    for _, c in pairs(train.carriages) do counts[c.name] = (counts[c.name] or 0) + 1 end
  end
  cache[home] = counts
  return counts
end

local function train_of(s, home)
  return trains_of(s, home)[1]
end

-- The footprint of the entity as it would stand, as an axis-aligned box around x,y.
local function box_of(proto, ent)
  local b = proto.collision_box
  local x1, y1, x2, y2 = b.left_top.x, b.left_top.y, b.right_bottom.x, b.right_bottom.y
  if RAIL[proto.type] then
    local r = math.max(-x1, -y1, x2, y2) -- curved pieces lie askew: take the whole square
    if proto.type == "straight-rail" and (ent.dir or "north") == "north" then return {x1, y1, x2, y2} end
    if proto.type == "straight-rail" and ent.dir == "east" then return {y1, x1, y2, x2} end
    return {-r, -r, r, r}
  end
  if ROLLING[proto.type] and (ent.dir == "east" or ent.dir == "west") then return {y1, x1, y2, x2} end
  return {x1, y1, x2, y2}
end

local function can_place(s, proto, ent, check)
  return s.can_place_entity{name = proto.name, position = {ent.x, ent.y}, direction = defines.direction[ent.dir or "north"],
    force = "player", build_check_type = check}
end

-- survey(json {entities}): per entity what a builder would find, without changing anything.
--   exists            it stands (rotate = true: a stop to rename, a train to give its schedule)
--   later             cannot be checked until the plan's rails lie (signals, stops, rolling stock)
--   clear = {{x, y}}  trees and rocks to cut first
--   waiting           only somebody standing there
--   error             cannot be placed, and why
--   box               footprint, for choosing where the worker stands
-- and the obstacles (things one cannot walk through) around what is still to do.
M.survey = function(json)
  local p = helpers.json_to_table(json)
  local s = game.surfaces[1]
  local out = {entities = {}, obstacles = {}}
  local fleets, rank = {}, {}
  local x1, y1, x2, y2 = 1e9, 1e9, -1e9, -1e9
  for i, ent in ipairs(p.entities) do
    local r = {}
    local proto, cost = proto_of(ent)
    if not proto then
      r.error = cost
    else
      r.box = box_of(proto, ent)
      r.cost = cost
      local here = standing(s, proto, ent)
      if not here and ROLLING[proto.type] and ent.home then
        local key = ent.home .. "/" .. proto.name
        rank[key] = (rank[key] or 0) + 1
        if (fleet(s, ent.home, fleets)[proto.name] or 0) >= rank[key] then r.exists = true end
      end
      if here then
        r.exists = true
        if ent.station and here.backer_name ~= ent.station then r.rotate = true end
        if ent.schedule and here.train.schedule == nil then r.rotate = true end
      elseif not r.exists then
        local b = r.box
        local area = {{ent.x + b[1], ent.y + b[2]}, {ent.x + b[3], ent.y + b[4]}}
        local free = can_place(s, proto, ent)
        if ROLLING[proto.type] then
          r.later = not free or nil -- needs its rails; nothing more can be said before they lie
        elseif free and BY_RAIL[proto.type] and not can_place(s, proto, ent, defines.build_check_type.manual) then
          r.later = true
        elseif not free then
          local what, wild = {}, {}
          for _, o in pairs(s.find_entities_filtered{area = area}) do
            local skip = {corpse = true, tree = true, ["simple-entity"] = true, character = true, ["item-entity"] = true}
            if not skip[o.type] and not (RAIL[proto.type] and (RAIL[o.type] or ROLLING[o.type])) then table.insert(what, o.name) end
          end
          local wide = {{area[1][1] - 0.5, area[1][2] - 0.5}, {area[2][1] + 0.5, area[2][2] + 0.5}}
          for _, o in pairs(s.find_entities_filtered{area = wide, type = {"tree", "simple-entity"}}) do
            table.insert(wild, {x = o.position.x, y = o.position.y})
          end
          local people = s.count_entities_filtered{area = area, type = {"character", "item-entity"}}
          local dry = s.count_tiles_filtered{area = area, collision_mask = "water_tile"} == 0
          if #wild > 0 then r.clear = wild end
          if #what == 0 and dry and #wild > 0 then
            -- only trees and rocks in the way
          elseif #what == 0 and dry and people > 0 then
            r.waiting = true
          else
            r.error = "cannot place " .. proto.name .. " at " .. ent.x .. "," .. ent.y .. " ("
              .. (#what > 0 and table.concat(what, ", ") or dry and "terrain" or "water") .. ")"
          end
        end
      end
      if not r.exists or r.rotate then
        x1, y1 = math.min(x1, ent.x), math.min(y1, ent.y)
        x2, y2 = math.max(x2, ent.x), math.max(y2, ent.y)
      end
    end
    out.entities[i] = r
  end
  if x1 <= x2 and (x2 - x1 > 2000 or y2 - y1 > 2000) then
    out.error = "the plan spans more than 2000 tiles: split it"
  elseif x1 <= x2 then
    local around = {{x1 - 12, y1 - 12}, {x2 + 12, y2 + 12}}
    for _, o in pairs(s.find_entities_filtered{area = around}) do
      if o.prototype.collision_mask.layers["player"] and o.type ~= "character" then
        local b = o.bounding_box
        table.insert(out.obstacles, {b.left_top.x, b.left_top.y, b.right_bottom.x, b.right_bottom.y})
      end
    end
    for _, t in pairs(s.find_tiles_filtered{area = around, collision_mask = "player"}) do
      table.insert(out.obstacles, {t.position.x, t.position.y, t.position.x + 1, t.position.y + 1})
    end
  end
  return helpers.table_to_json(out)
end

local STATE = {}
for name, value in pairs(defines.train_state) do STATE[value] = name end

local function train_info(train)
  local cars = {}
  for _, c in pairs(train.carriages) do cars[#cars + 1] = c.name end
  local records = {}
  for _, rec in pairs(train.schedule and train.schedule.records or {}) do records[#records + 1] = rec.station or "(rail)" end
  local front = train.front_stock
  return {id = train.id, state = STATE[train.state], manual = train.manual_mode, cars = cars, stations = records,
    x = front and math.floor(front.position.x) or nil, y = front and math.floor(front.position.y) or nil,
    at = train.station and train.station.backer_name or nil, items = train.get_item_count(),
    speed = math.floor(math.abs(train.speed) * 60 * 10) / 10}
end

-- verify(json entities): {ok, status?} per entity; signals report their state, stops their rail.
M.verify = function(json)
  local p = helpers.json_to_table(json)
  local s = game.surfaces[1]
  local out, fleets, rank = {}, {}, {}
  for i, ent in ipairs(p) do
    local r = {ok = false}
    local proto = proto_of(ent)
    if proto then
      local here = standing(s, proto, ent)
      if here then
        r.ok = true
        if proto.type == "train-stop" then
          r.station = here.backer_name
          r.rail = here.connected_rail ~= nil
        elseif BY_RAIL[proto.type] then
          r.rail = #here.get_connected_rails() > 0
        elseif ROLLING[proto.type] then
          r.train = here.train.id
        end
      elseif ROLLING[proto.type] and ent.home then
        local key = ent.home .. "/" .. proto.name
        rank[key] = (rank[key] or 0) + 1
        r.ok = (fleet(s, ent.home, fleets)[proto.name] or 0) >= rank[key]
        r.away = r.ok or nil
      end
    end
    out[i] = r
  end
  return helpers.table_to_json(out)
end

-- trains(json {stations = {...}} or {area = {x1, y1, x2, y2}}): the trains that call at those
-- stations, or stand in the area (bounded: at most 2000 tiles a side).
M.trains = function(json)
  local p = helpers.json_to_table(json)
  local s = game.surfaces[1]
  local out, seen = {}, {}
  local function add(train)
    if train and not seen[train.id] then
      seen[train.id] = true
      out[#out + 1] = train_info(train)
    end
  end
  if p.stations then
    for _, stop in pairs(game.train_manager.get_train_stops{station_name = p.stations, surface = s, force = "player"}) do
      for _, train in pairs(stop.get_train_stop_trains()) do add(train) end
      add(stop.get_stopped_train())
    end
  end
  if p.area and p.area[3] - p.area[1] <= 2000 and p.area[4] - p.area[2] <= 2000 then
    for _, e in pairs(s.find_entities_filtered{area = {{p.area[1], p.area[2]}, {p.area[3], p.area[4]}},
        type = {"locomotive", "cargo-wagon", "fluid-wagon"}, force = "player"}) do
      add(e.train)
    end
  end
  return helpers.table_to_json(out)
end

-- Jobs ------------------------------------------------------------------------------------
-- A job returns true when done, nil to be called again next tick, or a string: the failure.

local ops = {}

local function crafting(w)
  return w.crafts ~= nil or w.entity.crafting_queue_size > 0
end

ops.place = function(w, r, cmd)
  local e = w.entity
  local s = e.surface
  local proto, cost = proto_of(r)
  if not proto then return cost end
  local position = {x = r.x, y = r.y}
  if standing(s, proto, r) then return true end -- somebody else did it, or the plan was run twice
  if e.get_item_count(r.item) < cost then
    if crafting(w) then return nil end
    return "no " .. r.item
  end
  if dist(e.position, position) > e.build_distance then return "too far" end
  local rolling = ROLLING[proto.type]
  local check = BY_RAIL[proto.type] and defines.build_check_type.manual or nil
  if not can_place(s, proto, r, check) then
    cmd.waited = (cmd.waited or 0) + 1
    -- Somebody passing by or at work on the spot: give it half a minute.
    for _, other in pairs(s.find_entities_filtered{type = "character", position = position, radius = 3.5}) do
      if other ~= e and cmd.waited < WAIT_FOR_RAIL then return nil end
    end
    -- A signal, stop or carriage whose rail another worker is still laying.
    if (rolling or check) and (not check or can_place(s, proto, r)) and cmd.waited < WAIT_FOR_RAIL then return nil end
    if check and can_place(s, proto, r) then return "no rail beside " .. proto.name .. " at " .. r.x .. "," .. r.y end
    if rolling then return "no rail under " .. proto.name .. " at " .. r.x .. "," .. r.y end
    return "blocked at " .. r.x .. "," .. r.y
  end
  local built
  if rolling then
    built = s.create_entity{name = proto.name, position = position, orientation = HEADING[r.dir or "north"],
      force = e.force, raise_built = true, snap_to_train_stop = false}
  else
    built = s.create_entity{name = proto.name, position = position, direction = defines.direction[r.dir or "north"],
      force = e.force, raise_built = true}
  end
  if not built then return "cannot build " .. proto.name .. " at " .. r.x .. "," .. r.y end
  e.remove_item{name = r.item, count = cost}
  if r.station and built.type == "train-stop" then built.backer_name = r.station end
  if r.limit and built.type == "train-stop" then built.trains_limit = r.limit end
  return true
end

-- Fuel (or cargo) from the worker into the rolling stock at x,y. crew's put would find the
-- rail under the carriage first.
ops.put = function(w, r)
  local e = w.entity
  for _, c in pairs(e.surface.find_entities_filtered{type = {"locomotive", "cargo-wagon"}, position = {r.x, r.y},
      radius = 1, force = e.force}) do
    if not e.can_reach_entity(c) then return "too far" end
    if e.get_item_count(r.item) < r.count and crafting(w) then return nil end
    local count = math.min(r.count, e.get_item_count(r.item))
    if count > 0 then
      local moved = c.insert{name = r.item, count = count}
      if moved > 0 then e.remove_item{name = r.item, count = moved} end
    end
    return true
  end
  return true -- the train has left: nothing to fill
end

ops.name = function(w, r)
  local s = w.entity.surface
  for _, stop in pairs(s.find_entities_filtered{type = "train-stop", position = {r.x, r.y}, radius = 1, force = w.entity.force}) do
    if not w.entity.can_reach_entity(stop) then return "too far" end
    stop.backer_name = r.station
    return true
  end
  return "no train stop at " .. r.x .. "," .. r.y
end

-- A train that starts runs over whoever stands on its line, so the schedule is given only when
-- every station of it stands and no other worker is still at work inside the box around the
-- train and its stations (24 tiles wider). Checked once a second, for five minutes at most;
-- after that the job fails and a later round (the survey sees a train without a schedule)
-- tries again.
ops.schedule = function(w, r, cmd)
  local s = w.entity.surface
  local train
  for _, c in pairs(s.find_entities_filtered{type = {"locomotive", "cargo-wagon", "fluid-wagon"}, position = {r.x, r.y},
      radius = 1, force = w.entity.force}) do
    if not w.entity.can_reach_entity(c) then return "too far" end
    train = c.train
  end
  if not train and r.home then train = train_of(s, r.home) end
  if not train then return "no train at " .. r.x .. "," .. r.y end
  cmd.waited = (cmd.waited or 0) + 1
  if cmd.waited % 60 == 1 then
    local x1, y1, x2, y2 = 1e9, 1e9, -1e9, -1e9
    local function grow(p)
      x1, y1, x2, y2 = math.min(x1, p.x), math.min(y1, p.y), math.max(x2, p.x), math.max(y2, p.y)
    end
    for _, c in pairs(train.carriages) do grow(c.position) end
    cmd.missing = nil
    for _, rec in pairs(r.records) do
      local stops = rec.station and game.train_manager.get_train_stops{station_name = rec.station, surface = s, force = "player"} or {}
      if rec.station and #stops == 0 then cmd.missing = "station " .. rec.station .. " is not built" end
      for _, stop in pairs(stops) do grow(stop.position) end
    end
    for _, other in pairs(storage.claude.crew.workers) do
      local e = other.entity
      if other ~= w and e and e.valid and not other.loop and (other.cmd or #other.queue > 0)
          and e.position.x > x1 - 24 and e.position.x < x2 + 24 and e.position.y > y1 - 24 and e.position.y < y2 + 24 then
        cmd.missing = cmd.missing or (other.name .. " is still at work on the line")
      end
    end
  end
  if cmd.missing then
    if cmd.waited > 18000 then return cmd.missing end
    return nil
  end
  train.schedule = {current = 1, records = r.records}
  train.manual_mode = r.manual and true or false
  return true
end

M.on_tick = function()
  local crew = storage.claude and storage.claude.crew
  if not crew then return end
  for _, w in pairs(crew.workers) do
    local cmd = w.cmd
    if cmd and cmd.rail and cmd.type == "wait" and w.entity and w.entity.valid then
      local op = ops[cmd.rail.op]
      local ok, result
      if op then
        ok, result = pcall(op, w, cmd.rail, cmd) -- a bug here must never stop the game
        if not ok then result = "error: " .. tostring(result) end
      else
        result = "unknown job"
      end
      if result == true then
        w.cmd = nil
      elseif result then -- failed: as crew's fail() does
        w.error = "rail " .. tostring(cmd.rail.op) .. ": " .. result
        w.cmd, w.queue, w.loop, w.crafts = nil, {}, nil, nil
      else
        cmd.left = cmd.ticks -- still at it: keep the carrying wait alive
      end
    end
  end
end

return M
