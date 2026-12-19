-- The streamed player watches the factory in remote view: the camera glides to wherever
-- it is told and zooms, while the player's character stays parked.
--
--   look {player, x, y, zoom, ticks}   glide there over `ticks` (default 120)
--   release {player}                   back to the character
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
