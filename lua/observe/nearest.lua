-- Nearest tile of each resource to the spawn point.
local surface = game.surfaces[1]
local out = {}
for _, name in pairs{"iron-ore", "copper-ore", "coal", "stone"} do
  local found = surface.find_entities_filtered{name = name, position = {0, 0}, radius = 200}
  local e = surface.get_closest({0, 0}, found)
  if e then out[name] = {e.position.x, e.position.y} end
end
rcon.print(serpent.line(out))
