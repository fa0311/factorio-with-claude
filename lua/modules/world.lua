-- World: the read-only queries agent/world.py makes to keep runtime/world.db fresh.
--
-- Loaded once (bin/crew load world), so each call sends a few bytes: the same 5 kB of Lua sent
-- with every call took 300 ms to reach the game (a console command travels as an input action
-- and long ones take several ticks), and the map scan sends one call per 32 x 256 block.
-- agent/world.py sends this file inline when the module is not loaded (a fresh server).
-- Nothing here changes the game, and every search is bounded by the area it is given.
--
--   live(args)              one strip of the base box: machines, chest and turret contents,
--                           generators; the workers' inventories; flows, power and research
--                           when args.sample. args = {area, box, gen?, net?, sample, all_gens}
--   scan(x1, y1, x2, y2)    every entity, ore tile and water tile whose position is in the block
--
-- Each returns lines of text after a first line "ok" (one line per row, as world.py reads them).
local M = {}

M.version = function() return 1 end

local MACHINES = {"mining-drill", "furnace", "assembling-machine", "lab", "generator", "boiler", "inserter",
  "rocket-silo", "ammo-turret", "electric-turret", "radar", "offshore-pump"}
local STATUS
local function status_names()
  if not STATUS then
    STATUS = {}
    for k, v in pairs(defines.entity_status) do STATUS[v] = k end
  end
  return STATUS
end

M.live = function(a)
  if type(a) == "string" then a = helpers.json_to_table(a) end
  local s, f = game.surfaces[1], game.forces.player
  local names = status_names()
  local area, box = a.area, a.box
  local ax1, ax2, by1, by2 = area[1][1], area[2][1], box[1][2], box[2][2]
  local function inside(p) return p.x >= ax1 and p.x < ax2 and p.y >= by1 and p.y < by2 end
  local out = {"ok"}
  local function gen_line(g, all)
    out[#out + 1] = string.format("%s %d %.1f %.1f %d %.1f", all and "G" or "g", g.unit_number, g.position.x, g.position.y,
      g.electric_network_id or -1, g.prototype.get_max_power_output() * 60 / 1000)
  end
  for _, e in pairs(s.find_entities_filtered{area = area, force = f, type = MACHINES}) do
    local p = e.position
    if inside(p) then
      local t = e.type
      local crafter = t == "assembling-machine" or t == "furnace"
      local recipe = (crafter or t == "rocket-silo") and e.get_recipe()
      out[#out + 1] = string.format("m %d %s %s %.1f %.1f %s %s %d", e.unit_number, e.name, t, p.x, p.y,
        recipe and recipe.name or "-", names[e.status] or "-", crafter and e.products_finished or 0)
      if t == "generator" and not a.all_gens then gen_line(e, false) end
    end
  end
  for _, e in pairs(s.find_entities_filtered{area = area, force = f, type = {"container", "ammo-turret"}}) do
    local p = e.position
    if inside(p) then
      local inv = e.get_inventory(e.type == "container" and defines.inventory.chest or defines.inventory.turret_ammo)
      if inv then
        for _, st in pairs(inv.get_contents()) do
          out[#out + 1] = string.format("c %.1f %.1f %s %s %d", p.x, p.y, e.name, st.name, st.count)
        end
      end
    end
  end
  -- Characters move between strips: every call, all of them in the base box (workers and players).
  local seen = {}
  local function carried(e)
    if not (e and e.valid) or seen[e.unit_number] then return end
    seen[e.unit_number] = true
    local p = e.position
    if p.x < box[1][1] or p.x >= box[2][1] or p.y < by1 or p.y >= by2 then return end
    local inv = e.get_inventory(defines.inventory.character_main)
    if inv then
      for _, st in pairs(inv.get_contents()) do
        out[#out + 1] = string.format("k %.1f %.1f %s %s %d", p.x, p.y, e.name, st.name, st.count)
      end
    end
  end
  local crew = storage.claude and storage.claude.crew
  if crew and crew.workers then
    for _, w in pairs(crew.workers) do carried(w.entity) end
  end
  for _, player in pairs(game.connected_players) do carried(player.character) end
  if a.sample then
    local minute = defines.flow_precision_index.one_minute
    local items = f.get_item_production_statistics(s)
    for name in pairs(items.input_counts) do
      out[#out + 1] = string.format("s made:%s %.2f", name, items.get_flow_count{name = name, category = "input", precision_index = minute})
    end
    for name in pairs(items.output_counts) do
      out[#out + 1] = string.format("s used:%s %.2f", name, items.get_flow_count{name = name, category = "output", precision_index = minute})
    end
  end
  -- Power of the main network: the one with the most generator capacity (an arbitrary pole was
  -- often on a small island: "0.2 of 39.6 MW" while the plant made 17 MW). The generator of the
  -- main network last seen is looked up by its position; every generator of the box only when it
  -- is gone, its network changed, or all_gens (once per round of strips).
  local g = (a.sample or a.all_gens) and a.gen
    and s.find_entities_filtered{position = a.gen, radius = 0.5, type = "generator", force = f, limit = 1}[1]
  local main = g and g.electric_network_id
  if a.all_gens or (a.sample and (not main or main ~= a.net)) then
    local nets, first = {}, {}
    for _, q in pairs(s.find_entities_filtered{area = box, force = f, type = "generator"}) do
      gen_line(q, true)
      local id = q.electric_network_id
      if id then
        nets[id] = (nets[id] or 0) + q.prototype.get_max_power_output()
        first[id] = first[id] or q
      end
    end
    local cap = 0
    main = nil
    for id, c in pairs(nets) do if c > cap then main, cap = id, c end end
    g = main and first[main]
  end
  if a.sample and g then
    local pole
    for _, q in pairs(s.find_entities_filtered{position = g.position, radius = 16, type = "electric-pole", force = f}) do
      if q.electric_network_id == main then pole = q break end
    end
    if pole then
      local stats, used = pole.electric_network_statistics, 0
      for name in pairs(stats.input_counts) do
        used = used + stats.get_flow_count{name = name, category = "input", precision_index = defines.flow_precision_index.five_seconds}
      end
      out[#out + 1] = string.format("s power:used_kw %.1f", used * 60 / 1000)
    end
  end
  if g then out[#out + 1] = string.format("n %d %.1f %.1f", main, g.position.x, g.position.y) end
  if a.sample then
    out[#out + 1] = string.format("s research:progress %.4f", f.current_research and f.research_progress or 0)
    out[#out + 1] = "s evolution " .. game.forces.enemy.get_evolution_factor(s)
  end
  out[#out + 1] = "r " .. (f.current_research and f.current_research.name or "-")
  out[#out + 1] = "t " .. game.tick
  return table.concat(out, "\n")
end

local SKIP = {character = true, ["item-entity"] = true, fish = true, unit = true, corpse = true,
  ["smoke-with-trigger"] = true}

M.scan = function(x1, y1, x2, y2)
  local s = game.surfaces[1]
  local area = {{x1, y1}, {x2, y2}}
  local out = {"ok"}
  for _, e in pairs(s.find_entities_filtered{area = area}) do
    local p = e.position
    if p.x >= x1 and p.x < x2 and p.y >= y1 and p.y < y2 then
      if e.type == "resource" then
        out[#out + 1] = "r " .. e.name .. " " .. math.floor(p.x) .. " " .. math.floor(p.y) .. " " .. e.amount
      elseif not SKIP[e.type] then
        local b = e.bounding_box
        out[#out + 1] = string.format("e %s %s %.2f %.2f %d %s %.2f %.2f %.2f %.2f",
          e.name, e.type, p.x, p.y, e.direction, e.force.name,
          b.left_top.x, b.left_top.y, b.right_bottom.x, b.right_bottom.y)
      end
    end
  end
  for _, t in pairs(s.find_tiles_filtered{area = area, collision_mask = "water_tile"}) do
    out[#out + 1] = "w " .. t.position.x .. " " .. t.position.y
  end
  return table.concat(out, "\n")
end

return M
