-- The streamed player watches the factory in remote view: the camera glides to wherever
-- it is told and zooms, while the player's character stays parked.
--
--   look {player, x, y, zoom, ticks}   glide there over `ticks` (default 120)
--   release {player}                   back to the character
--   sight {player, cx, cy, r}          what the player's force sees of the (2r+1)^2 chunks
--                                      around chunk (cx, cy), r <= 8: "ok " then one digit per
--                                      chunk, row by row from the north-west: 0 uncharted,
--                                      1 charted (the map's old picture), 2 visible (live)
--
-- In remote view a charted chunk out of radar range shows only the map's old picture, and an
-- uncharted one is black: agent/cameraman.py asks `sight` before each move and keeps the view
-- on visible ground (bin/look too). One call reads at most 289 chunks: microseconds.
local M = {}

local function state()
  storage.claude = storage.claude or {}
  storage.claude.camera = storage.claude.camera or {}
  return storage.claude.camera
end

local function ease(t) return t * t * (3 - 2 * t) end

M.look = function(player_name, x, y, zoom, ticks)
  local player = game.get_player(player_name)
  if not (player and player.connected) then return "no player" end
  local from = player.position
  local from_zoom = player.zoom
  if player.controller_type ~= defines.controllers.remote then
    player.set_controller{type = defines.controllers.remote, position = from, surface = player.surface}
  end
  state()[player_name] = {
    from = {x = from.x, y = from.y}, to = {x = x, y = y},
    from_zoom = from_zoom, to_zoom = zoom or from_zoom,
    start = game.tick, ticks = math.max(1, ticks or 120),
  }
  return "ok"
end

M.release = function(player_name)
  local player = game.get_player(player_name)
  state()[player_name] = nil
  if player and player.character then
    player.set_controller{type = defines.controllers.character, character = player.character}
  end
  return "ok"
end

M.sight = function(player_name, cx, cy, r)
  local player = game.get_player(player_name)
  if not player then return "no player" end
  local force, surface = player.force, game.surfaces[1]
  cx, cy = math.floor(cx), math.floor(cy)
  r = math.max(0, math.min(8, math.floor(r or 6)))
  local out = {}
  for y = cy - r, cy + r do
    for x = cx - r, cx + r do
      local c = {x, y}
      out[#out + 1] = force.is_chunk_visible(surface, c) and "2" or force.is_chunk_charted(surface, c) and "1" or "0"
    end
  end
  return "ok " .. table.concat(out)
end

M.on_tick = function()
  for name, move in pairs(state()) do
    local player = game.get_player(name)
    if not (player and player.connected) or player.controller_type ~= defines.controllers.remote then
      state()[name] = nil
    else
      local t = math.min(1, (game.tick - move.start) / move.ticks)
      local k = ease(t)
      player.teleport{x = move.from.x + (move.to.x - move.from.x) * k, y = move.from.y + (move.to.y - move.from.y) * k}
      player.zoom = move.from_zoom + (move.to_zoom - move.from_zoom) * k
      if t >= 1 then state()[name] = nil end
    end
  end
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
if M.on_tick then M.on_tick = crash_guard("camera", "on_tick", M.on_tick) end
if M.events then
  local names = {}
  for name, id in pairs(defines.events) do names[id] = name end
  for id, fn in pairs(M.events) do M.events[id] = crash_guard("camera", names[id] or tostring(id), fn) end
end

return M
