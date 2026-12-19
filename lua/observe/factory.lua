-- Machines by kind and status, depot chest contents, power and research: the factory at a glance.
local s, f = game.surfaces[1], game.forces.player
local names = {}
for k, v in pairs(defines.entity_status) do names[v] = k end
local kinds = {}
for _, e in pairs(s.find_entities_filtered{force = f, type = {"mining-drill", "furnace", "assembling-machine", "lab", "generator", "boiler", "inserter"}}) do
  local k = e.name
  kinds[k] = kinds[k] or {}
  local st = names[e.status] or "?"
  kinds[k][st] = (kinds[k][st] or 0) + 1
end
local out = {}
for k, v in pairs(kinds) do
  local parts = {}
  for st, n in pairs(v) do parts[#parts + 1] = n .. " " .. st end
  out[#out + 1] = k .. ": " .. table.concat(parts, ", ")
end
table.sort(out)
for _, c in pairs(s.find_entities_filtered{force = f, type = "container"}) do
  local items = {}
  for _, st in pairs(c.get_inventory(defines.inventory.chest).get_contents()) do
    items[#items + 1] = st.count .. " " .. st.name
  end
  if #items > 0 then out[#out + 1] = "chest " .. c.position.x .. "," .. c.position.y .. ": " .. table.concat(items, ", ") end
end
local pole = s.find_entities_filtered{type = "electric-pole", force = f}[1]
if pole then
  local stats = pole.electric_network_statistics
  local made, used = 0, 0
  for name in pairs(stats.output_counts) do
    made = made + stats.get_flow_count{name = name, category = "output", precision_index = defines.flow_precision_index.five_seconds}
  end
  for name in pairs(stats.input_counts) do
    used = used + stats.get_flow_count{name = name, category = "input", precision_index = defines.flow_precision_index.five_seconds}
  end
  out[#out + 1] = string.format("power: %.0f kW used, %.0f kW made", used * 60 / 1000, made * 60 / 1000)
end
local stats = f.get_item_production_statistics(s)
for _, item in pairs{"iron-plate", "copper-plate", "coal", "automation-science-pack"} do
  out[#out + 1] = string.format("%s: %.1f/min", item, stats.get_flow_count{name = item, category = "input", precision_index = defines.flow_precision_index.one_minute})
end
local r = f.current_research
out[#out + 1] = "research: " .. (r and (r.name .. " " .. math.floor(f.research_progress * 100) .. "%") or "none") .. "  tick " .. game.tick
rcon.print(table.concat(out, "\n"))
