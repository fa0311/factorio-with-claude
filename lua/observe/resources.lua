-- Count resource tiles within 150 tiles of the spawn point, by resource name.
local surface = game.surfaces[1]
local counts = {}
for _, e in pairs(surface.find_entities_filtered{type = "resource", position = {0, 0}, radius = 150}) do
  counts[e.name] = (counts[e.name] or 0) + 1
end
rcon.print(serpent.line(counts))
