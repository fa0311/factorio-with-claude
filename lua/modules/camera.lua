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

return M
