-- Players (position, inventory) and the nearest patch centre of each resource.
local out = {players = {}, resources = {}}
for _, p in pairs(game.connected_players) do
  local inv = p.character and p.get_main_inventory()
  out.players[p.name] = {
    pos = {math.floor(p.position.x), math.floor(p.position.y)},
    items = inv and inv.get_contents() or nil,
  }
end
local surface = game.surfaces[1]
local sums = {}
for _, e in pairs(surface.find_entities_filtered{type = "resource", position = {0, 0}, radius = 200}) do
  local s = sums[e.name] or {n = 0, x = 0, y = 0, amount = 0}
  s.n, s.x, s.y, s.amount = s.n + 1, s.x + e.position.x, s.y + e.position.y, s.amount + e.amount
  sums[e.name] = s
end
for name, s in pairs(sums) do
  out.resources[name] = {tiles = s.n, centre = {math.floor(s.x / s.n), math.floor(s.y / s.n)}, amount = s.amount}
end
out.tick = game.tick
rcon.print(serpent.line(out))
