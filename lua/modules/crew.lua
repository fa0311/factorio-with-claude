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

-- Walking ---------------------------------------------------------------------
-- One plan per walk, in this order:
--   1. free:  a worker whose body overlaps a building, a cliff or another worker is a start the
--             pathfinder rejects. It first steps (straight, a tile or two) to the nearest free spot.
--   2. stand: the goal is a place to stand. A goal covered by a building (a chest, a turret) is
--             reached by standing within STAND tiles of it; a goal the pathfinder finds boxed in
--             (by inserters, belts, other chests) within BOXED tiles. Reach is 10, so whatever the
--             walk was for (put, take, store, build) still reaches.
--   3. route: a goal further than DIRECT tiles is reached through waypoints from the router
--             (agent/route.py: A* over world.db with water, cliffs and buildings), asked through
--             route_wanted / route_give. Each leg between two waypoints is one pathfinder request
--             at full resolution, short enough to stay within the pathfinder's budget. A leg with
--             no path is reported to the router as blocked and the route is planned again from
--             where the worker stands, MAX_REPLANS times. Without a router (not running, or no
--             route on the known map) the goal is asked directly.
--   4. follow: the worker steers along each segment of the path (towards a point LOOK tiles
--             ahead of its projection on the segment), not straight at the next point, so it never
--             cuts a corner into the gap between two machines or into a cliff.
-- The walk fails "no path to X,Y" only after all of that (the director and explore read that text).

local DIRECT = 48         -- tiles: a goal this close is one pathfinder request; further ones go by route
local LEG_RADIUS = 2      -- tiles: how close to a route waypoint is close enough
local STAND = 2.5         -- tiles: a goal covered by a building is reached by standing this close to it
local BOXED = 7           -- tiles: a goal with no path at its own radius (boxed in, or in a lake) is reached
                          -- by standing this close to it: within reach (10) of whatever stands there
local ROUTE_WAIT = 600    -- ticks a walk waits for the router's answer
local ROUTER_ALIVE = 1800 -- ticks: the router counts as running when it asked this recently
local MAX_REPLANS = 3     -- routes planned again (around a leg with no path) before a walk gives up
local MAX_REQUESTS = 15   -- pathfinder requests for one walk (re-plans after being blocked) before it gives up
local LOOK = 0.8          -- tiles: steer towards a point this far ahead on the path segment
local STEP_TICKS = 45     -- ticks a worker spends stepping out of a wedge
local STEP = 1.5          -- tiles: a free tile centre this near is stepped to straight
local NARROW = 0.3        -- tiles: a start with something this close to the worker's body is a narrow place
-- What a character cannot stand in: these layers of the character's own mask.
local SOLID = {"player", "is_object"}

-- The walk's last few steps, for bin/crew status (path) and for finding out why one failed
-- (storage.claude.crew.workers[NAME].trail: the last TRAIL notes with their ticks).
local TRAIL = 8
local function note(w, text)
  w.path_note = text
  local trail = w.trail or {}
  w.trail = trail
  trail[#trail + 1] = game.tick .. " " .. text
  if #trail > TRAIL then table.remove(trail, 1) end
end

local function stats()
  local s = state()
  s.path_stats = s.path_stats or {asked = 0, path = 0, busy = 0, none = 0}
  return s.path_stats
end

local function count(key)
  local st = stats()
  st[key] = (st[key] or 0) + 1
end

-- Is anything a character collides with standing at p, besides `self`? Bounded: the
-- character's own 0.4-tile box and `margin` round it (a worker pressed against a cliff's slanted
-- box is a start the pathfinder rejects, 2026-12-20 at -195,-288). `characters` counts other
-- workers too (a start touching another worker is rejected; a goal with a worker on it is not covered).
local function covered(surface, p, self, characters, margin)
  local r = 0.2 + (margin or 0)
  for _, o in pairs(surface.find_entities_filtered{
      area = {{p.x - r, p.y - r}, {p.x + r, p.y + r}}, collision_mask = SOLID}) do
    if o ~= self and (characters or o.type ~= "character") then return true end
  end
  -- Water (2026-12-20: a worker at 633,-89.6 stood with an edge of its body over the shore).
  for _, c in ipairs({{-r, -r}, {r, -r}, {-r, r}, {r, r}}) do
    if surface.get_tile(p.x + c[1], p.y + c[2]).collides_with("player") then return true end
  end
  return false
end

local function steer(e, from, to)
  local angle = math.atan2(to.y - from.y, to.x - from.x)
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

-- The leg being walked: the next route waypoint, or the goal itself with the walk's radius.
-- kind: "escape" (out of a wedge), "via" (to a route waypoint) or "final" (to the goal).
local function leg(cmd)
  if cmd.escape then return cmd.escape, 0.3, "escape" end
  local via = cmd.via and cmd.via[cmd.vi]
  if via then return via, LEG_RADIUS, "via" end
  return {x = cmd.x, y = cmd.y}, cmd.r, "final"
end

local function ask(w, cmd)
  local e = w.entity
  local goal, radius, kind = leg(cmd)
  cmd.waypoints, cmd.index, cmd.ask_at = nil, 1, nil
  cmd.requests = (cmd.requests or 0) + 1
  cmd.kind, cmd.final = kind, kind == "final"
  local from = cmd.start or e.position
  -- Full resolution, except a goal asked directly from far away (no router, or no route on the
  -- known map): the pathfinder's budget runs out at full resolution on a long way round.
  -- The escape from a wedge (a gap narrower than a tile between two machines, a cliff's corner)
  -- is asked at a quarter tile, where the gap is a way out; it is a few tiles long.
  local res = (kind == "escape" and 2) or (dist(from, goal) > 2 * DIRECT and -2) or 0
  cmd.path_id = e.surface.request_path{
    bounding_box = e.prototype.collision_box,
    collision_mask = e.prototype.collision_mask, -- buildings, cliffs, water, trees, other characters
    start = from,
    goal = goal,
    force = e.force,
    radius = radius,
    entity_to_ignore = e,
    path_resolution_modifier = res,
    pathfind_flags = {prefer_straight_paths = true, cache = false},
  }
  state().paths[cmd.path_id] = w.name
  count("asked")
end

local function want_route(w, cmd)
  local s = state()
  if not (s.router_at and game.tick - s.router_at < ROUTER_ALIVE) then
    cmd.via, cmd.vi = {}, 1   -- no router: the goal is asked directly
    return false
  end
  s.route_seq = (s.route_seq or 0) + 1
  s.route_wanted = s.route_wanted or {}
  local p = w.entity.position
  cmd.route_id, cmd.route_until = s.route_seq, game.tick + ROUTE_WAIT
  s.route_wanted[w.name] = {id = s.route_seq, from = {p.x, p.y}, to = {cmd.x, cmd.y}, avoid = cmd.avoid}
  note(w, string.format("asking the router for %.0f,%.0f", cmd.x, cmd.y))
  return true
end

-- From a free start: ask the router for a far goal, else the pathfinder for the goal.
local function onward(w, cmd, from)
  cmd.phase = "leg"
  if dist(from, {x = cmd.x, y = cmd.y}) > DIRECT and want_route(w, cmd) then
    cmd.phase = "route"
    return
  end
  cmd.via, cmd.vi = cmd.via or {}, 1
  return ask(w, cmd)
end

-- Plan the walk from where the worker stands: free its start, set the goal's radius, ask a route.
local function plan(w, cmd)
  local e = w.entity
  local pos = e.position
  cmd.phase, cmd.start, cmd.via, cmd.vi, cmd.escape = "leg", nil, nil, 1, nil
  cmd.waypoints, cmd.path_id, cmd.mark = nil, nil, nil
  if not cmd.r then
    local goal = {x = cmd.x, y = cmd.y}
    cmd.r = cmd.radius or 0.5
    if cmd.r < STAND and covered(e.surface, goal, e, false) then cmd.r = STAND end
  end
  if covered(e.surface, pos, e, true, NARROW) then
    -- In a narrow place (a gap between two machines or inserters, a cliff's corner, pressed
    -- against another worker): the full-resolution pathfinder finds no way out of a gap narrower
    -- than its tile grid (2026-12-20: workers in the 1-tile gap of an inserter row at -11,-38).
    -- A worker overlapping something first steps to the nearest free spot; then it walks, at a
    -- quarter tile, to the nearest free tile centre, which the legs start from.
    count("freed")
    local surface = e.surface
    local spot = covered(surface, pos, e, true, 0.1) and surface.find_non_colliding_position("character", pos, 3, 0.25)
    cmd.escape = surface.find_non_colliding_position("character", spot or pos, 5, 1, true)
    if cmd.escape and dist(pos, cmd.escape) <= STEP then
      -- A free tile centre right next to the worker: step there straight (near cliffs the
      -- pathfinder rejects even a quarter-tile way out, 2026-12-20 at -196,-288).
      spot, cmd.escape = cmd.escape, nil
    end
    if spot then
      cmd.phase, cmd.step, cmd.step_until = "free", spot, game.tick + STEP_TICKS
      note(w, string.format("stepping out of a wedge to %.1f,%.1f", spot.x, spot.y))
      return
    end
    if cmd.escape and dist(pos, cmd.escape) > 0.3 then return ask(w, cmd) end
    cmd.escape = nil
  end
  return onward(w, cmd, pos)
end

local function give_up(w, cmd)
  stop(w)
  note(w, string.format("no path to %.1f,%.1f within %.1f tiles (%s leg, %d waypoints, %d re-plans)",
    cmd.x, cmd.y, cmd.r or 0, tostring(cmd.kind), cmd.via and #cmd.via or 0, cmd.replans or 0))
  return fail(w, string.format("no path to %.0f,%.0f", cmd.x, cmd.y))
end

-- The pathfinder found no way for the leg being walked.
local function no_path(w, cmd)
  if cmd.kind == "escape" then
    -- No way to the tile centre: go on from the free spot itself.
    cmd.escape = nil
    return onward(w, cmd, cmd.start or w.entity.position)
  end
  if cmd.final then
    if cmd.r < BOXED then
      -- The goal is boxed in (by inserters, belts, chests): stand anywhere within reach of it.
      cmd.r = BOXED
      note(w, string.format("no path to %.1f,%.1f: standing within %d tiles of it", cmd.x, cmd.y, BOXED))
      return ask(w, cmd)
    end
    if #cmd.via == 0 and not cmd.routed and want_route(w, cmd) then
      -- A near goal the pathfinder found no way to (a cliff band between, the way round longer
      -- than its budget): ask the router after all, once.
      cmd.routed, cmd.phase = true, "route"
      return
    end
    return give_up(w, cmd)
  end
  -- A leg of a route: the known map was wrong there (built over since the last scan, or never
  -- scanned). Tell the router and plan again from here.
  cmd.replans = (cmd.replans or 0) + 1
  if cmd.replans > MAX_REPLANS then return give_up(w, cmd) end
  local via = cmd.via[cmd.vi]
  cmd.avoid = cmd.avoid or {}
  table.insert(cmd.avoid, {via.x, via.y})
  note(w, string.format("no path to waypoint %.0f,%.0f: planning around it", via.x, via.y))
  plan(w, cmd)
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

local make_way

handlers.walk = function(w, cmd)
  local e = w.entity
  local pos = e.position -- read once: each read of a position makes a new table
  if cmd.v ~= 2 then
    -- A walk begun by the old code (before a reload): plan it again.
    if cmd.leg_goal then cmd.x, cmd.y = cmd.leg_goal.x, cmd.leg_goal.y end
    for _, k in ipairs({"path_id", "waypoints", "index", "res", "nopath", "loose", "fine", "legs", "leg",
                        "leg_goal", "shared_tried", "route", "from", "busy", "ask_at", "mark", "requests"}) do cmd[k] = nil end
    cmd.v, cmd.phase = 2, nil
  end
  local goal = {x = cmd.x, y = cmd.y}
  if dist(pos, goal) <= (cmd.r or cmd.radius or 0.5) + 0.4 then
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
    return ask(w, cmd)
  end
  -- Interrupted (flee put this walk back in the queue and cleared its path): plan again from here.
  if cmd.phase == "leg" and not cmd.path_id and not cmd.waypoints and not cmd.ask_at then cmd.phase = nil end
  if not cmd.phase then
    stop(w)
    return plan(w, cmd)
  end
  if cmd.phase == "free" then
    if dist(pos, cmd.step) > 0.15 and game.tick < cmd.step_until then
      return steer(e, pos, cmd.step)
    end
    stop(w)
    -- Ask from the free spot even if the worker could not quite get there: the pathfinder
    -- rejects a start inside something.
    cmd.start = cmd.step
    cmd.phase, cmd.step = "leg", nil
    if cmd.escape and dist(cmd.start, cmd.escape) > 0.3 then return ask(w, cmd) end
    cmd.escape = nil
    return onward(w, cmd, cmd.start)
  end
  if cmd.phase == "route" then
    if cmd.route_id and game.tick < cmd.route_until then return end -- the router has not answered yet
    if cmd.route_id then
      cmd.route_id = nil
      -- A router that is alive and late is asked again (3 times): the goal asked directly is the
      -- game's shortest way, through a nest if it lies there (2026-12-21: 1 walk in 12 went direct).
      cmd.route_tries = (cmd.route_tries or 0) + 1
      if cmd.route_tries <= 3 and want_route(w, cmd) then return end
      cmd.via, cmd.vi = {}, 1 -- no answer in time: ask the goal directly
    end
    cmd.phase = "leg"
    return ask(w, cmd)
  end
  if not cmd.path_id then
    if cmd.ask_at and game.tick < cmd.ask_at then return end
    stop(w)
    return ask(w, cmd)
  end
  if not cmd.waypoints then return end -- the pathfinder has not answered yet

  local points = cmd.waypoints
  local target = points[cmd.index]
  while target and dist(pos, target) < 0.4 do
    cmd.prev = target
    cmd.index = cmd.index + 1
    target = points[cmd.index]
  end
  if not target then
    stop(w)
    cmd.start = nil
    if cmd.kind == "escape" then
      cmd.escape = nil -- out of the wedge: on from here
      return onward(w, cmd, pos)
    end
    if not cmd.final then
      cmd.vi, cmd.requests = cmd.vi + 1, 0 -- this waypoint is reached: on to the next leg
      return ask(w, cmd)
    end
    -- The path ends within the radius; a worker pushed off it (by a belt) asks again.
    if cmd.requests < MAX_REQUESTS then return ask(w, cmd) end
    return fail(w, "blocked")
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
      -- Another worker standing in the way: ask it to step aside (as for a build).
      local ahead = e.surface.find_entities_filtered{type = "character", position = target, radius = 1.5}
      if #ahead > 0 then make_way(ahead, pos, w) end
      if cmd.requests >= MAX_REQUESTS then
        stop(w)
        return fail(w, "blocked")
      end
      cmd.mark = nil
      stop(w)
      return plan(w, cmd)
    end
  end

  -- Steer along the segment from the last point to the next, towards a point LOOK tiles ahead of
  -- the worker's projection on it: the worker keeps to the path instead of cutting its corners.
  -- (The hot path: inline, not through steer.)
  local a = cmd.prev or pos
  local ax, ay = target.x, target.y
  local sx, sy = ax - a.x, ay - a.y
  local len2 = sx * sx + sy * sy
  if len2 > 0.01 then
    local t = ((pos.x - a.x) * sx + (pos.y - a.y) * sy) / len2 + LOOK / math.sqrt(len2)
    if t < 1 then
      if t < 0 then t = 0 end
      ax, ay = a.x + sx * t, a.y + sy * t
    end
  end
  local angle = math.atan2(ay - pos.y, ax - pos.x)
  local octant = math.floor((angle + math.pi / 8) / (math.pi / 4)) % 8
  local direction = (4 + octant * 2) % 16
  -- Setting the state costs about five times reading it: set only when it changes.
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

-- Step aside: a crew worker standing where another must build (or in another worker's way)
-- walks to a free spot ASIDE tiles from that spot (more than the largest building's
-- half-width), for at most ASIDE_TICKS, then plans its own walk again from there. It walks to a
-- spot, not blindly in a direction: a blind walk slid workers into the gaps between machines.
local ASIDE = 6
local ASIDE_TICKS = 90

make_way = function(passers, position, builder)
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
      local v = VECTOR[dir]
      local spot = c.surface.find_non_colliding_position("character",
        {position.x + v[1] * ASIDE, position.y + v[2] * ASIDE}, 2, 0.5)
      if spot then other.aside = {x = spot.x, y = spot.y, untill = game.tick + ASIDE_TICKS} end
    end
  end
end

-- Wire a power switch's two copper terminals to the poles at wires[1] and wires[2], as a player
-- does with a copper cable in hand (one per wire). A terminal that is wired already is left
-- alone. Returns nil, or what is missing.
local SWITCH_TERMINALS = {"power_switch_left_copper", "power_switch_right_copper"}
local function wire_switch(w, switch, wires)
  local e = w.entity
  for i, at in ipairs(wires or {}) do
    local id = defines.wire_connector_id[SWITCH_TERMINALS[i]]
    local terminal = id and switch.get_wire_connector(id, true)
    if terminal and terminal.connection_count == 0 then
      local pole = e.surface.find_entities_filtered{type = "electric-pole", position = {at[1], at[2]}, radius = 0.6, force = e.force}[1]
      if not pole then return "no pole at " .. at[1] .. "," .. at[2] end
      if e.get_item_count("copper-cable") < 1 then return "no copper-cable" end
      local ok = terminal.connect_to(pole.get_wire_connector(defines.wire_connector_id.pole_copper, true), true, defines.wire_origin.player)
      if not ok then return "cannot wire the switch to the pole at " .. at[1] .. "," .. at[2] end
      e.remove_item{name = "copper-cable", count = 1}
    end
  end
end

-- Wire a pole's copper to the poles at wires[i], as a player does with a copper cable in hand
-- (one per wire). A pole built beside the ghost of a fallen pole is wired to the ghost by the
-- game and to nothing that carries power (2026-12-21: a tie pole stood between two networks,
-- unwired, and the stone patch stayed dark). Wires that stand are left alone.
local function wire_pole(w, pole, wires)
  local e = w.entity
  local mine = pole.get_wire_connector(defines.wire_connector_id.pole_copper, true)
  for _, at in ipairs(wires or {}) do
    local other = e.surface.find_entities_filtered{type = "electric-pole", position = {at[1], at[2]}, radius = 0.6, force = e.force}[1]
    if not other then return "no pole at " .. at[1] .. "," .. at[2] end
    local theirs = other.get_wire_connector(defines.wire_connector_id.pole_copper, true)
    if not mine.is_connected_to(theirs, defines.wire_origin.player) then
      if e.get_item_count("copper-cable") < 1 then return "no copper-cable" end
      if not mine.connect_to(theirs, true, defines.wire_origin.player) then
        return "cannot wire the pole to the pole at " .. at[1] .. "," .. at[2]
      end
      e.remove_item{name = "copper-cable", count = 1}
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
  -- A belt laid over by a splitter (or a faster belt) is fast-replaced, as a player does when
  -- the spot is not free for a script but is for a hand (2026-12-20: three splitters on
  -- coal-nw-export's trunk were never placed: the belt under them blocked the script check).
  if not old and not e.surface.can_place_entity{name = name, position = position, direction = direction, force = e.force}
      and e.surface.can_place_entity{name = name, position = position, direction = direction, force = e.force,
        build_check_type = defines.build_check_type.manual} then
    local b = prototypes.entity[name].collision_box
    local under = e.surface.find_entities_filtered{type = {"transport-belt", "underground-belt", "splitter"}, force = e.force,
      area = {{position.x + b.left_top.x, position.y + b.left_top.y}, {position.x + b.right_bottom.x, position.y + b.right_bottom.y}}}
    if #under > 0 then old = under[1] end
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
  -- priority {"left"/"right"}: a splitter's output priority, as a player sets it in its window.
  if cmd.priority and built.type == "splitter" then built.splitter_output_priority = cmd.priority end
  -- wires {{x, y}, {x, y}}: a power switch wired to a pole on each side, then closed (the plan
  -- never says on or off: the sentinel opens it in a blackout and closes it again).
  if cmd.wires and built.type == "power-switch" then
    local missing = wire_switch(w, built, cmd.wires)
    built.power_switch_state = true
    if missing then note(w, "switch at " .. cmd.x .. "," .. cmd.y .. ": " .. missing) end
  end
  if cmd.wires and built.type == "electric-pole" then
    local missing = wire_pole(w, built, cmd.wires)
    if missing then note(w, "pole at " .. cmd.x .. "," .. cmd.y .. ": " .. missing) end
  end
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
  if cmd.wires and target.type == "power-switch" then
    local missing = wire_switch(w, target, cmd.wires)
    if missing then return fail(w, missing) end
    return done(w)
  end
  if cmd.wires and target.type == "electric-pole" then
    local missing = wire_pole(w, target, cmd.wires)
    if missing then return fail(w, missing) end
    return done(w)
  end
  if cmd.dir then
    target.direction = defines.direction[cmd.dir]
    -- No event tells of a script's turn: the world journal is told (world.db's dir column).
    pcall(remote.call, "claude", "call", "world", "touch", target)
  end
  if cmd.recipe then set_recipe(w, target, cmd.recipe) end
  if cmd.priority and target.type == "splitter" then target.splitter_output_priority = cmd.priority end
  done(w)
end

-- Flip a power switch by hand (a player clicks it): state true closes it (power flows), false
-- opens it. The worker must stand within reach. wires: wire a terminal whose wire is gone first.
handlers.toggle = function(w, cmd)
  local e = w.entity
  local target = e.surface.find_entities_filtered{name = "power-switch", position = {cmd.x, cmd.y}, radius = 1.5, force = e.force}[1]
  if not target then return fail(w, "no power switch") end
  if not e.can_reach_entity(target) then return fail(w, "too far") end
  if cmd.wires then
    local missing = wire_switch(w, target, cmd.wires)
    if missing then note(w, "switch: " .. missing) end
  end
  target.power_switch_state = cmd.state and true or false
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

-- Pick items of one kind off the belts within reach of x,y, as a player does over a belt
-- (2026-12-20: in a blackout the only coal near the dry boilers lay on stopped belts).
handlers.take_belt = function(w, cmd)
  local e = w.entity
  local want = cmd.count or 50
  local got = 0
  for _, b in pairs(e.surface.find_entities_filtered{
    type = {"transport-belt", "underground-belt", "splitter"}, position = {cmd.x, cmd.y}, radius = math.min(cmd.radius or 6, 10),
  }) do
    if got >= want then break end
    if e.can_reach_entity(b) then
      for i = 1, b.get_max_transport_line_index() do
        local line = b.get_transport_line(i)
        local n = math.min(line.get_item_count(cmd.item), want - got)
        if n > 0 then
          local moved = e.insert{name = cmd.item, count = n}
          if moved > 0 then line.remove_item{name = cmd.item, count = moved}; got = got + moved end
        end
      end
    end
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
    type = {"mining-drill", "furnace", "boiler", "inserter", "lab", "assembling-machine", "locomotive"},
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
  local main = e.get_main_inventory()
  for _, corpse in pairs(e.surface.find_entities_filtered{
    type = "character-corpse", position = e.position, radius = e.reach_distance - 1,
  }) do
    -- Only what fits: a corpse mined into a full inventory spills on the ground.
    local inv = corpse.get_inventory(defines.inventory.character_corpse)
    local used = inv and (#inv - inv.count_empty_stacks()) or 0
    if main and used >= main.count_empty_stacks() then return fail(w, "loot: inventory full") end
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

-- Vehicles (agent/heavy.py, docs/heavy.md) ------------------------------------------------------
-- A worker drives a car or tank as a player does: it gets in from beside it, steers with the
-- riding state (the game's own acceleration, turning, fuel and collisions), fires the vehicle's
-- selected gun with the shooting state, reloads gun and burner from its own inventory, and
-- throws capsules from the seat (the game allows a driver that; its own guns it cannot use).
--   board  {x, y, radius?, fuel?, ammo?, capsule?}  get into the nearest vehicle without a driver
--                                    within `radius` (3) of x,y. A worker farther off than the
--                                    game's enter distance walks straight at the vehicle first (from
--                                    at most CAR.approach tiles; no walk command has to hit a spot
--                                    beside it). Fuel and ammunition go from the worker's inventory
--                                    into the vehicle, now and as they run low
--   drive  {x, y, radius?, speed?, pass?}  path-find for the vehicle's own box and drive there,
--                                    firing at any enemy in gun range on the way; pass: do not
--                                    stop at the goal (a waypoint)
--   engage {x, y, radius, back={x,y}, retreat?, standoff?, seconds?, every?}  fight the nest
--                                    around x,y (radius at most 64): drive to the nearest spawner
--                                    or worm until `standoff` tiles off, fire at what is in range,
--                                    throw a capsule at a pack; ends with w.car_result = clear |
--                                    hurt | no ammo | timeout | stuck, and for all but clear the
--                                    vehicle drives to `back` first
--   alight {}                        stop and get out
--   hold   {seconds?}                stay as it is until the next order or for `seconds` (600): in a
--                                    vehicle the brake is on, the gun fires at what comes in range
--                                    and is kept loaded. The tool's drivers end every queue with it,
--                                    so a waiting driver is never "idle" (the director takes idle
--                                    workers off the roster home on foot)
--   need   {item, count}             the worker must carry `count` of `item`: else its queue ends
--                                    with the number missing in the error
-- A worker in a vehicle never flees (it is `brave` until it gets out). Any other command given to
-- a worker in a vehicle first puts the brake on (an order that replaced a drive left the throttle
-- open and the tank ran on, 2026-12-21); walk and leave fail there: alight first.
local CAR = {
  enter = 3,          -- game: tiles a character may be from a vehicle to get in (character prototype)
  approach = 40,      -- tiles: from farther off than this, board fails instead of walking at the vehicle
  turn = 0.008,       -- orientation (1 = a full turn) off the heading before the driver steers
  swing = 0.1,        -- off by more than this: brake and turn on the spot before going on
  near = 3,           -- tiles: a waypoint counts as passed
  watch = 180,        -- ticks between two looks whether the vehicle still moves
  moved = 1.5,        -- tiles it must have moved in that time
  stuck = 4,          -- looks in a row without movement before the command gives up
  back = 45,          -- ticks of reversing after a look without movement
  direct = 12,        -- tiles: nearer than this the driver steers straight at the goal
  fuel_low = 5, ammo_low = 30,   -- items left in the vehicle when the driver tops it up
}

local function car_brake(e, car)
  local acc = defines.riding.acceleration.nothing
  if math.abs(car.speed) > 0.01 then acc = defines.riding.acceleration.braking end
  e.riding_state = {acceleration = acc, direction = defines.riding.direction.straight}
end

local function car_fail(w, message)
  local e = w.entity
  if e.vehicle then
    e.riding_state = {acceleration = defines.riding.acceleration.braking, direction = defines.riding.direction.straight}
  end
  return fail(w, message)
end

-- The index and range of the vehicle's gun that takes this ammunition.
local function car_gun(car, ammo)
  local item = prototypes.item[ammo]
  local cat = item and item.ammo_category and item.ammo_category.name
  local ok, guns = pcall(function() return car.prototype.indexed_guns end)
  if not (ok and guns and cat) then return nil end
  for i, g in ipairs(guns) do
    local ap = g.attack_parameters
    for _, c in pairs(ap and ap.ammo_categories or {}) do
      if c == cat then return i, ap.range end
    end
  end
end

-- Fuel and ammunition from the driver's inventory into the vehicle (a player drags them over).
local function car_supply(w, car)
  local kit = w.car
  if not kit then return end
  local main = w.entity.get_main_inventory()
  local fuel = car.get_fuel_inventory()
  if fuel and kit.fuel and fuel.get_item_count(kit.fuel) < CAR.fuel_low then
    local have = main.get_item_count(kit.fuel)
    if have > 0 then
      local moved = fuel.insert{name = kit.fuel, count = have}
      if moved > 0 then main.remove{name = kit.fuel, count = moved} end
    end
  end
  local ammo = car.get_inventory(defines.inventory.car_ammo)
  if ammo and kit.ammo and ammo.get_item_count(kit.ammo) < CAR.ammo_low then
    -- From the main inventory; when that is empty, from the driver's own ammunition slots (`arm`
    -- puts a stack of the same magazines there, and a driver cannot use its own gun).
    local from = main
    local have = from.get_item_count(kit.ammo)
    if have == 0 then
      from = w.entity.get_inventory(defines.inventory.character_ammo)
      have = from and from.get_item_count(kit.ammo) or 0
    end
    if have > 0 then
      local moved = ammo.insert{name = kit.ammo, count = have}
      if moved > 0 then from.remove{name = kit.ammo, count = moved} end
    end
  end
end

local function car_rounds(w, car)
  local kit = w.car
  if not (kit and kit.ammo) then return 0 end
  local ammo = car.get_inventory(defines.inventory.car_ammo)
  local own = w.entity.get_inventory(defines.inventory.character_ammo)
  return (ammo and ammo.get_item_count(kit.ammo) or 0) + w.entity.get_main_inventory().get_item_count(kit.ammo)
    + (own and own.get_item_count(kit.ammo) or 0)
end

-- Fire the selected gun at the nearest enemy in its range (looked up every 15 ticks, bounded by
-- the gun's range). Returns that enemy.
local function car_fire(w, car, tick)
  local e, kit = w.entity, w.car
  if not (kit and kit.range) then return nil end
  if (tick + phase(w)) % 15 == 0 then
    w.car_enemy = e.surface.find_nearest_enemy{position = car.position, max_distance = kit.range, force = e.force}
  end
  local enemy = w.car_enemy
  if enemy and enemy.valid then
    e.shooting_state = {state = defines.shooting.shooting_enemies, position = enemy.position}
    return enemy
  end
  w.car_enemy = nil
end

local function car_steer(e, car, target, limit)
  local p = car.position
  local want = (math.atan2(target.x - p.x, p.y - target.y) / (2 * math.pi)) % 1   -- 0 north, 0.25 east
  local off = (want - car.orientation + 0.5) % 1 - 0.5
  local dir = defines.riding.direction.straight
  if off > CAR.turn then dir = defines.riding.direction.right
  elseif off < -CAR.turn then dir = defines.riding.direction.left end
  local acc = defines.riding.acceleration.nothing
  local speed = car.speed
  if math.abs(off) > CAR.swing then
    if math.abs(speed) > 0.03 then acc = defines.riding.acceleration.braking end
  elseif speed < limit then acc = defines.riding.acceleration.accelerating
  elseif speed > limit * 1.3 then acc = defines.riding.acceleration.braking end
  e.riding_state = {acceleration = acc, direction = dir}
end

local function car_ask(w, cmd, car, goal, radius)
  local box = car.prototype.collision_box
  local grow = 0.5   -- room on each side: the driver cuts corners between waypoints
  cmd.asks = (cmd.asks or 0) + 1
  cmd.path_id = car.surface.request_path{
    bounding_box = {{box.left_top.x - grow, box.left_top.y - grow}, {box.right_bottom.x + grow, box.right_bottom.y + grow}},
    collision_mask = car.prototype.collision_mask,
    start = car.position,
    goal = goal,
    force = car.force,
    radius = radius,
    entity_to_ignore = car,
    path_resolution_modifier = dist(car.position, goal) > 200 and -2 or -1,
    pathfind_flags = {prefer_straight_paths = true, cache = false},
  }
  state().paths[cmd.path_id] = w.name
end

-- The pathfinder's answer for a drive or an engage (called from the path event below).
local function car_path(w, cmd, event)
  cmd.path_id = nil
  if event.path then
    local points = {}
    for i, point in ipairs(event.path) do points[i] = point.position end
    cmd.waypoints, cmd.index = points, 1
  elseif event.try_again_later then
    cmd.ask_at = game.tick + 60
  elseif (cmd.asks or 0) >= 2 then
    cmd.direct = true    -- no way for the box (a wood, mostly: a tank goes through trees): steer straight
  else
    cmd.ask_at = game.tick + 30
  end
end

-- One tick of driving towards `goal`: "arrived", "moving" or "stuck".
local function car_roll(w, cmd, car, goal, radius, limit, pass)
  local e, tick = w.entity, game.tick
  local p = car.position
  local left = dist(p, goal)
  if left <= radius then
    cmd.goal_key, cmd.waypoints, cmd.path_id, cmd.direct = nil, nil, nil, nil
    if not pass then car_brake(e, car) end
    return "arrived"
  end
  local key = math.floor(goal.x) .. ":" .. math.floor(goal.y)
  if cmd.goal_key ~= key then
    cmd.goal_key, cmd.waypoints, cmd.path_id, cmd.direct, cmd.asks, cmd.ask_at = key, nil, nil, nil, 0, nil
    cmd.seen_at, cmd.seen = tick, {x = p.x, y = p.y}
    cmd.still = 0
  end
  local straight = cmd.direct or left < CAR.direct
  if not straight and not cmd.waypoints then
    car_brake(e, car)
    cmd.seen_at = tick   -- waiting for the pathfinder is not being stuck
    if not cmd.path_id and tick >= (cmd.ask_at or 0) then car_ask(w, cmd, car, goal, radius) end
    return "moving"
  end
  if tick - cmd.seen_at >= CAR.watch then
    if dist(p, cmd.seen) < CAR.moved then
      cmd.still = cmd.still + 1
      if cmd.still >= CAR.stuck then return "stuck" end
      cmd.back_until = tick + CAR.back
      cmd.waypoints, cmd.path_id = nil, nil   -- and ask again from where it then stands
    else
      cmd.still = 0
    end
    cmd.seen_at, cmd.seen = tick, {x = p.x, y = p.y}
  end
  if cmd.back_until then
    if tick < cmd.back_until then
      e.riding_state = {acceleration = defines.riding.acceleration.reversing, direction = defines.riding.direction.straight}
      return "moving"
    end
    cmd.back_until = nil
  end
  local target = goal
  if not straight then
    local points = cmd.waypoints
    while cmd.index < #points and dist(p, points[cmd.index]) < CAR.near do cmd.index = cmd.index + 1 end
    target = points[cmd.index] or goal
    if cmd.index >= #points and dist(p, target) < CAR.near then target = goal end
  end
  if left < 8 and not pass then limit = math.min(limit, 0.08) end
  car_steer(e, car, target, limit)
  return "moving"
end

-- The projectile a thrown item makes (as lua/modules/assault.lua does for a worker on foot).
local function car_capsule(item)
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

-- Throw one capsule at the pack when at least `pack` enemy units stand within the throw's range
-- (one bounded search per `every` ticks; the item leaves the inventory, its projectile flies).
local function car_throw(w, cmd, car, tick)
  local kit = w.car
  if not (kit and kit.capsule) or tick < (cmd.throw_at or 0) then return end
  cmd.throw_at = tick + (cmd.every or 300)
  local e = w.entity
  local main = e.get_main_inventory()
  if main.get_item_count(kit.capsule) < 1 then return end
  local t = car_capsule(kit.capsule)
  if not t then return end
  local p = car.position
  local reach = math.min(t.range, 25)
  local units = e.surface.find_entities_filtered{force = "enemy", type = "unit", position = p, radius = reach, limit = 60}
  if #units < (cmd.pack or 4) then return end
  local sx, sy = 0, 0
  for _, u in pairs(units) do sx, sy = sx + u.position.x, sy + u.position.y end
  local aim = {x = sx / #units, y = sy / #units}
  main.remove{name = kit.capsule, count = 1}
  e.surface.create_entity{name = t.projectile, position = p, target = aim, source = e, force = e.force,
    speed = t.speed, max_range = t.range}
  cmd.thrown = (cmd.thrown or 0) + 1
end

local function car_board(w, cmd)
  local e = w.entity
  if not e.vehicle then
    local car = cmd.car
    if not (car and car.valid) then
      local at = {x = cmd.x, y = cmd.y}
      local gap
      car = nil
      for _, c in pairs(e.surface.find_entities_filtered{type = "car", force = e.force, position = at,
          radius = math.min(cmd.radius or 3, 10), limit = 8}) do
        local g = dist(c.position, at)
        if not c.get_driver() and (not gap or g < gap) then car, gap = c, g end
      end
      if not car then return fail(w, string.format("no vehicle without a driver at %.0f,%.0f", cmd.x, cmd.y)) end
      cmd.car = car
    end
    if car.get_driver() then
      stop(w)
      return fail(w, "the vehicle has a driver")
    end
    local p, q = e.position, car.position
    local gap = dist(p, q)
    local box = car.prototype.collision_box
    if gap > CAR.enter + math.max(box.right_bottom.x, box.right_bottom.y) then
      -- Too far to get in: walk straight at the vehicle, as a player does (the walk command's
      -- goal would be the vehicle's own tile: "walk: blocked", 2026-12-21).
      local tick = game.tick
      if not cmd.give_up then
        if gap > CAR.approach then
          return fail(w, string.format("too far (%.0f tiles from the vehicle: walk to within %d first)", gap, CAR.approach))
        end
        cmd.give_up = tick + 120 + math.ceil(gap / 0.1)   -- a worker runs 0.15 tiles a tick
      end
      if tick > cmd.give_up then
        stop(w)
        return fail(w, string.format("could not reach the vehicle at %.0f,%.0f (%.1f tiles off, something in the way)", q.x, q.y, gap))
      end
      return steer(e, p, q)
    end
    if cmd.give_up then stop(w) end
    car.set_driver(e)
    if not e.vehicle then return fail(w, "could not get in") end
  end
  local car = e.vehicle
  cmd.car = nil
  local brave = w.brave or false          -- what it was before it first got in (alight gives it back)
  if w.car then brave = w.car.brave end
  w.car = {fuel = cmd.fuel, ammo = cmd.ammo, capsule = cmd.capsule, brave = brave}
  w.brave, w.car_result = true, nil
  if cmd.ammo then
    local index, range = car_gun(car, cmd.ammo)
    if index then
      car.selected_gun_index = index
      w.car.range = range
    end
  end
  car_supply(w, car)
  done(w)
end

local function car_alight(w)
  local e = w.entity
  local car = e.vehicle
  if car then
    if math.abs(car.speed) > 0.01 then return car_brake(e, car) end
    e.riding_state = {acceleration = defines.riding.acceleration.nothing, direction = defines.riding.direction.straight}
    car.set_driver(nil)
  end
  if w.car then w.brave = w.car.brave or nil end
  w.car, w.car_enemy = nil, nil
  done(w)
end

local function car_drive(w, cmd)
  local e = w.entity
  local car = e.vehicle
  if not car then return fail(w, "not in a vehicle") end
  local tick = game.tick
  if (tick + phase(w)) % 60 == 0 then
    car_supply(w, car)
    local burner = car.burner
    if burner and not burner.currently_burning and car.get_fuel_inventory().is_empty() then
      return car_fail(w, "no fuel")
    end
  end
  car_fire(w, car, tick)
  local got = car_roll(w, cmd, car, {x = cmd.x, y = cmd.y}, cmd.radius or 3, cmd.speed or 0.2, cmd.pass)
  if got == "arrived" then return done(w) end
  if got == "stuck" then return car_fail(w, string.format("stuck at %.0f,%.0f", car.position.x, car.position.y)) end
end

local function car_engage(w, cmd)
  local e = w.entity
  local car = e.vehicle
  if not car then return fail(w, "not in a vehicle") end
  local tick = game.tick
  cmd.started = cmd.started or tick
  if (tick + phase(w)) % 60 == 0 then car_supply(w, car) end
  car_fire(w, car, tick)
  car_throw(w, cmd, car, tick)
  local why
  if car.health < car.max_health * (cmd.retreat or 0.35) then why = "hurt"
  elseif (tick + phase(w)) % 60 == 0 and car_rounds(w, car) == 0 then why = "no ammo"
  elseif cmd.seconds and tick - cmd.started > cmd.seconds * 60 then why = "timeout" end
  if not why and (not (cmd.target and cmd.target.valid) or tick >= (cmd.look_at or 0)) then
    cmd.look_at = tick + 60
    local p = car.position
    local best, gap
    local found = e.surface.find_entities_filtered{force = "enemy", type = {"unit-spawner", "turret"},
      position = {cmd.x, cmd.y}, radius = math.min(cmd.radius or 50, 64)}
    for _, t in pairs(found) do
      local g = dist(p, t.position)
      if not gap or g < gap then best, gap = t, g end
    end
    cmd.target, cmd.left = best, #found
    if not best then
      w.car_result = {why = "clear", tick = tick, thrown = cmd.thrown}
      car_brake(e, car)
      return done(w)
    end
  end
  if not why then
    local got = car_roll(w, cmd, car, cmd.target.position, cmd.standoff or 12, cmd.speed or 0.12)
    if got == "stuck" then why = "stuck" end
  end
  if why then
    w.car_result = {why = why, tick = tick, left = cmd.left, thrown = cmd.thrown}
    local b = cmd.back or car.position
    w.cmd = {type = "drive", x = b.x, y = b.y, radius = 4}
  end
end

-- An error in the driving code must not leave the throttle open: brake, then fail as usual.
local function car_guard(fn)
  return function(w, cmd)
    local ok, err = pcall(fn, w, cmd)
    if not ok then
      if w.entity.valid and w.entity.vehicle then
        w.entity.riding_state = {acceleration = defines.riding.acceleration.braking, direction = defines.riding.direction.straight}
      end
      w.error = "lua: " .. tostring(err)
      w.cmd, w.queue, w.loop = nil, {}, nil
    end
  end
end

-- The driver's bookkeeping when its vehicle is gone (destroyed under it): it is a worker on foot again.
local function car_lost(w)
  if w.car then w.brave = w.car.brave or nil end
  w.car, w.car_enemy = nil, nil
end

local function car_hold(w, cmd)
  local e, tick = w.entity, game.tick
  cmd.started = cmd.started or tick
  if tick - cmd.started > (cmd.seconds or 600) * 60 then return done(w) end
  local car = e.vehicle
  if not car then
    if w.car then car_lost(w) end
    return
  end
  if math.abs(car.speed) > 0.01 or not cmd.braked then
    car_brake(e, car)
    cmd.braked = true
  end
  if (tick + phase(w)) % 60 == 0 then car_supply(w, car) end
  car_fire(w, car, tick)
end

local function car_need(w, cmd)
  local have = w.entity.get_item_count(cmd.item)
  if have < cmd.count then
    return fail(w, string.format("%d %s missing (has %d of %d)", cmd.count - have, cmd.item, have, cmd.count))
  end
  done(w)
end

-- Every other command, given to a worker that sits in a vehicle: the brake first (the riding state
-- stays as the last drive left it: a tank whose driver was ordered to walk ran on with the
-- throttle open). Walking and leaving the game are not done from a seat. Workers that never
-- boarded pay one table lookup.
local CAR_OWN = {board = true, alight = true, drive = true, engage = true, hold = true, need = true}
for name, fn in pairs(handlers) do
  if not CAR_OWN[name] then
    local unseated = name == "walk" or name == "leave"
    handlers[name] = function(w, cmd)
      if w.car then
        local e = w.entity
        local car = e.vehicle
        if car then
          if math.abs(car.speed) > 0.01 or not cmd.car_braked then
            car_brake(e, car)
            cmd.car_braked = true
          end
          if unseated then return fail(w, "in a vehicle (alight first)") end
        else
          car_lost(w)
        end
      end
      return fn(w, cmd)
    end
  end
end

handlers.board = car_guard(car_board)
handlers.alight = car_guard(car_alight)
handlers.drive = car_guard(car_drive)
handlers.engage = car_guard(car_engage)
handlers.hold = car_guard(car_hold)
handlers.need = car_guard(car_need)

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
  if w.aside then -- asked to make way (make_way): walk to the free spot first
    local a, at = w.aside, w.entity.position
    if a.x and tick < a.untill and dist(at, a) > 0.3 then return steer(w.entity, at, a) end
    w.aside = nil
    stop(w)
    -- A walk under way is planned again from where the worker now stands.
    if w.cmd and w.cmd.type == "walk" then w.cmd.phase = nil end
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
    if cmd.type == "drive" or cmd.type == "engage" then return car_path(w, cmd, event) end
    local goal = leg(cmd)
    if event.path then
      count("path")
      local points = {}
      for i, point in ipairs(event.path) do points[i] = point.position end
      cmd.waypoints, cmd.index, cmd.prev, cmd.busy = points, 1, w.entity.position, 0
      note(w, string.format("%d points to %.1f,%.1f", #points, goal.x, goal.y)
        .. ((cmd.kind == "via" and string.format(" (waypoint %d of %d to %.0f,%.0f)", cmd.vi, #cmd.via, cmd.x, cmd.y))
            or (cmd.kind == "escape" and " (out of a wedge)") or ""))
    elseif event.try_again_later then
      -- Ask again only after a while: asking every tick while the pathfinder is busy floods it
      -- (2026-12-20: 3.8 million requests, UPS 49). Busy waits longer the more it repeats.
      count("busy")
      cmd.path_id = nil
      cmd.busy = math.min((cmd.busy or 0) + 1, 6)
      cmd.ask_at = game.tick + 30 * (2 ^ cmd.busy)
      note(w, string.format("pathfinder busy (to %.1f,%.1f)", goal.x, goal.y))
    else
      count("none")
      cmd.path_id = nil
      no_path(w, cmd)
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
  -- loop == "next": a standing job is changed without breaking the pass in hand; the new job
  -- starts when the queue runs out. (2026-12-21: the ammunition loops were rewritten every
  -- minute, each rewrite sent every hauler back to the depot, and the far turrets stood dry
  -- while the hauler carried 565 magazines.)
  if loop == "next" and w.loop and (w.cmd or #w.queue > 0) and not w.error then
    w.loop = json
    return "ok"
  end
  w.loop = loop and json or nil
  if replace or loop then
    w.queue, w.cmd, w.crafts = {}, nil, nil
    stop(w)
  end
  w.error = nil
  for _, cmd in ipairs(helpers.json_to_table(json)) do table.insert(w.queue, cmd) end
  return "ok"
end

-- The router (agent/route.py, called by the director every pass): route_wanted() lists the
-- walks waiting for a route as JSON [{name, id, from = {x, y}, to = {x, y}, avoid = {{x, y}...}}],
-- and marks the router as running; route_give(json) answers {name = {id, via = {{x, y}...}}}
-- (no via: no route on the known map, the goal is asked directly).
M.route_wanted = function()
  local s = state()
  s.router_at = game.tick
  local out = {}
  for name, r in pairs(s.route_wanted or {}) do
    local w = s.workers[name]
    if w and w.cmd and w.cmd.type == "walk" and w.cmd.route_id == r.id then
      out[#out + 1] = {name = name, id = r.id, from = r.from, to = r.to, avoid = r.avoid}
    else
      s.route_wanted[name] = nil
    end
  end
  if #out == 0 then return "[]" end
  return helpers.table_to_json(out)
end

M.route_give = function(json)
  local s = state()
  s.route_wanted = s.route_wanted or {}
  for name, answer in pairs(helpers.json_to_table(json) or {}) do
    local r = s.route_wanted[name]
    if r and r.id == answer.id then s.route_wanted[name] = nil end
    local w = s.workers[name]
    local cmd = w and w.cmd
    if cmd and cmd.type == "walk" and cmd.route_id == answer.id then
      cmd.route_id, cmd.via, cmd.vi = nil, {}, 1
      for i, p in ipairs(answer.via or {}) do cmd.via[i] = {x = p[1], y = p[2]} end
      count(#cmd.via > 0 and "routed" or "unrouted")
    end
  end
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

-- vehicles(json): {names = [...]}: each named worker's place, health, command and, when it sits in
-- a vehicle, the vehicle's health, speed, fuel and rounds (agent/heavy.py). VEHICLE_VERSION tells
-- the tool that the handlers board / drive / engage / alight are loaded.
local VEHICLE_VERSION = 2
M.vehicle_version = function() return "ok " .. VEHICLE_VERSION end

M.vehicles = function(json)
  local q = json and helpers.json_to_table(json) or {}
  local s, out = state(), {}
  local function r1(v) return math.floor(v * 10 + 0.5) / 10 end
  for _, name in pairs(q.names or {}) do
    local w = s.workers[name]
    if w and w.entity and w.entity.valid then
      local e = w.entity
      local p = e.position
      local row = {x = r1(p.x), y = r1(p.y), hp = math.floor(e.health), doing = w.cmd and w.cmd.type or nil,
        queued = #w.queue, error = w.error, result = w.car_result, left = w.cmd and w.cmd.left or nil}
      local car = e.vehicle
      if car then
        local fuel = car.get_fuel_inventory()
        row.car = {name = car.name, hp = math.floor(car.health), max = car.max_health, speed = r1(car.speed * 60),
          fuel = fuel and fuel.get_item_count() or 0, rounds = car_rounds(w, car)}
      end
      out[name] = row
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
