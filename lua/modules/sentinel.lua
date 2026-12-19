-- Sentinel: the game tells us the moment something of ours is hit or lost.
--
-- Nothing here scans the map and nothing runs per tick. Event handlers write short records
-- into a ring buffer in `storage`; agent/sentinel.py reads them once a second:
--
--   poll {ack}    events with id > ack (those up to ack are dropped for good), plus counters
--   peek {}       the same without dropping anything
--   reset {}      forget everything (tests)
--
-- Records ({id, tick, t, ...}):
--   died   a building of ours was destroyed: name, type, x, y, by (killer name), by_force
--   hurt   a building of ours was damaged by an enemy: name, x, y, hp (0..1), by.
--          At most one per 16-tile cell every 5 seconds; `hits` counts what was left out.
--   worker one of our characters died: x, y, by
--   group  an enemy attack group finished gathering and sets off: x, y, count
--   nest   enemies settled a new base: x, y, name
local M = {}

local PLAYER = 1      -- force index of "player"
local RING = 256      -- records kept until the agent reads them
local CELL = 16
local QUIET = 300     -- ticks between two hurt records of one cell

local function state()
  storage.claude = storage.claude or {}
  local s = storage.claude.sentinel
  if not s then
    s = {events = {}, seq = 0, hurt = {},
         counters = {died = 0, hurt = 0, workers = 0, groups = 0, nests = 0, kills = 0, dropped = 0}}
    storage.claude.sentinel = s
  end
  return s
end

local function record(s, r)
  s.seq = s.seq + 1
  r.id, r.tick = s.seq, game.tick
  if #s.events >= RING then
    table.remove(s.events, 1)
    s.counters.dropped = s.counters.dropped + 1
  end
  s.events[#s.events + 1] = r
end

local function round(v) return math.floor(v * 100 + 0.5) / 100 end

local function who(event)
  local cause = event.cause or event.source
  local force = event.force
  return cause and cause.valid and cause.name or nil, force and force.valid and force.name or nil
end

local function died(event)
  local e = event.entity
  if not (e and e.valid) then return end
  local s = state()
  if e.force_index ~= PLAYER then
    if e.type == "unit" then s.counters.kills = s.counters.kills + 1 end
    return
  end
  local by, by_force = who(event)
  local p = e.position
  if e.type == "character" then
    s.counters.workers = s.counters.workers + 1
    record(s, {t = "worker", x = round(p.x), y = round(p.y), by = by, by_force = by_force})
    return
  end
  s.counters.died = s.counters.died + 1
  record(s, {t = "died", name = e.name, type = e.type, x = p.x, y = p.y, by = by, by_force = by_force})
end

-- The module host subscribes to every event without filters, so this runs for each bullet
-- that hits a biter too: the first line is all those calls cost.
local function damaged(event)
  local e = event.entity
  if e.force_index ~= PLAYER then return end
  local force = event.force
  if not (force and force.valid) or force.index == PLAYER or e.type == "character" then return end
  local s = state()
  s.counters.hurt = s.counters.hurt + 1
  local p = e.position
  local key = math.floor(p.x / CELL) .. ":" .. math.floor(p.y / CELL)
  local last = s.hurt[key]
  if last and game.tick - last.tick < QUIET then
    last.hits = last.hits + 1
    return
  end
  local by = who(event)
  record(s, {t = "hurt", name = e.name, x = p.x, y = p.y, by = by, hits = last and last.hits or 0,
             hp = round((event.final_health or e.health or 0) / math.max(1, e.max_health or 1))})
  s.hurt[key] = {tick = game.tick, hits = 0}
end

local function gathered(event)
  local g = event.group
  if not (g and g.valid) or g.force.index == PLAYER then return end
  local s = state()
  s.counters.groups = s.counters.groups + 1
  record(s, {t = "group", x = round(g.position.x), y = round(g.position.y), count = #g.members})
end

local function settled(event)
  local e = event.entity
  if not (e and e.valid) then return end
  local s = state()
  s.counters.nests = s.counters.nests + 1
  record(s, {t = "nest", name = e.name, x = e.position.x, y = e.position.y})
end

M.events = {
  [defines.events.on_entity_died] = died,
  [defines.events.on_entity_damaged] = damaged,
  [defines.events.on_unit_group_finished_gathering] = gathered,
  [defines.events.on_biter_base_built] = settled,
}

local function report(s, from)
  local out = {}
  for _, r in ipairs(s.events) do
    if r.id > from then out[#out + 1] = r end
  end
  return helpers.table_to_json({tick = game.tick, seq = s.seq, events = out, counters = s.counters})
end

M.poll = function(ack)
  local s = state()
  ack = tonumber(ack) or 0
  -- Drop what the agent has seen. The buffer is short, so this stays cheap.
  if #s.events > 0 and s.events[1].id <= ack then
    local keep = {}
    for _, r in ipairs(s.events) do
      if r.id > ack then keep[#keep + 1] = r end
    end
    s.events = keep
  end
  for key, last in pairs(s.hurt) do
    if game.tick - last.tick >= QUIET then s.hurt[key] = nil end
  end
  return report(s, ack)
end

M.peek = function()
  return report(state(), 0)
end

M.reset = function()
  storage.claude.sentinel = nil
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
if M.on_tick then M.on_tick = crash_guard("sentinel", "on_tick", M.on_tick) end
if M.events then
  local names = {}
  for name, id in pairs(defines.events) do names[id] = name end
  for id, fn in pairs(M.events) do M.events[id] = crash_guard("sentinel", names[id] or tostring(id), fn) end
end

return M
