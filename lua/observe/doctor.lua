local A = {mode = "summary"} --ARGS (agent/doctor.py replaces this line)
-- Read-only snapshot of the factory for bin/doctor. Three modes:
--   summary            counts per 32-tile column (to page the scan), power networks, research,
--                      item flows, losses, enemies near our buildings
--   scan x1 x2 y1 y2   every entity of ours whose centre lies in the strip, with what the
--                      diagnosis needs: status, belt links and contents, inserter targets,
--                      machine inventories, electric network ids
-- Nothing here changes the game or prints to the chat.
local s, f = game.surfaces[1], game.forces.player
local status_name = {}
for k, v in pairs(defines.entity_status) do status_name[v] = k end
local skip = {character = true, ["character-corpse"] = true, corpse = true, ["item-entity"] = true,
  ["entity-ghost"] = true, ["tile-ghost"] = true, ["item-request-proxy"] = true, car = true,
  ["spider-vehicle"] = true, ["combat-robot"] = true, ["construction-robot"] = true, ["logistic-robot"] = true}

local function bag(inv)
  if not inv then return nil end
  local t, any = {}, false
  for _, st in pairs(inv.get_contents()) do
    t[st.name] = (t[st.name] or 0) + st.count
    any = true
  end
  return any and t or nil
end

if A.mode == "summary" then
  local out = {tick = game.tick, speed = game.speed, columns = {}, protos = {}}
  local cells, ncells = {}, 0
  local bx1, by1, bx2, by2 = 1e9, 1e9, -1e9, -1e9
  local net_pole, gens = {}, {}
  -- Bounded like every live search: A.ax1..A.ay2 (agent/doctor.py passes the base box), else
  -- 2000 tiles around the spawn (the 4000-tile rule of docs/agents.md).
  local LIMIT = 2000
  local area = {{A.ax1 or -LIMIT, A.ay1 or -LIMIT}, {A.ax2 or LIMIT, A.ay2 or LIMIT}}
  for _, e in pairs(s.find_entities_filtered{area = area, force = f}) do
    if not skip[e.type] then
      local p = e.position
      local col = tostring(math.floor(p.x / 32))
      out.columns[col] = (out.columns[col] or 0) + 1
      local k = math.floor(p.x / 8) .. ":" .. math.floor(p.y / 8)
      if not cells[k] then
        cells[k] = {x = (math.floor(p.x / 8) + 0.5) * 8, y = (math.floor(p.y / 8) + 0.5) * 8}
        ncells = ncells + 1
      end
      if p.x < bx1 then bx1 = p.x end
      if p.y < by1 then by1 = p.y end
      if p.x > bx2 then bx2 = p.x end
      if p.y > by2 then by2 = p.y end
      if not out.protos[e.name] then
        local pr = e.prototype
        local r = {type = e.type}
        if pr.electric_energy_source_prototype then
          r.electric = true
          local ok, w = pcall(function() return pr.get_max_energy_usage() end)
          if ok and w then r.max_w = w * 60 end
          local ok2, g = pcall(function() return pr.get_max_power_output() end)
          if ok2 and g then r.gen_w = g * 60 end
        end
        if e.type == "electric-pole" then
          r.supply = pr.get_supply_area_distance()
          r.wire = pr.get_max_wire_distance()
        end
        local b = pr.collision_box
        r.w = math.ceil(b.right_bottom.x - b.left_top.x)
        r.h = math.ceil(b.right_bottom.y - b.left_top.y)
        out.protos[e.name] = r
      end
      if e.type == "electric-pole" then
        local id = e.electric_network_id
        if id and not net_pole[id] then net_pole[id] = e end
      end
    end
  end
  out.box = {bx1, by1, bx2, by2}

  -- Power, one entry per electric network that has a pole of ours.
  out.networks = {}
  for id, pole in pairs(net_pole) do
    local st = pole.electric_network_statistics
    local n = {id = id, made = {}, used = {}}
    local five = defines.flow_precision_index.five_seconds
    for name in pairs(st.output_counts) do
      local v = st.get_flow_count{name = name, category = "output", precision_index = five}
      if v > 0 then n.made[name] = v * 60 end
    end
    for name in pairs(st.input_counts) do
      local v = st.get_flow_count{name = name, category = "input", precision_index = five}
      if v > 0 then n.used[name] = v * 60 end
    end
    out.networks[#out.networks + 1] = n
  end

  -- Research.
  local r = f.current_research
  out.research = {queue = {}, lab_speed = f.laboratory_speed_modifier}
  for _, t in pairs(f.research_queue) do out.research.queue[#out.research.queue + 1] = t.name end
  if r then
    out.research.name = r.name
    out.research.progress = f.research_progress
    out.research.units = r.research_unit_count
    out.research.unit_seconds = r.research_unit_energy / 60
    out.research.packs = {}
    for _, ing in pairs(r.research_unit_ingredients) do out.research.packs[ing.name] = ing.amount end
  end

  -- Item flows over the last minute and the last ten (made = "input", used = "output").
  local stats = f.get_item_production_statistics(s)
  out.flows = {}
  local one, ten = defines.flow_precision_index.one_minute, defines.flow_precision_index.ten_minutes
  local names = {}
  for name in pairs(stats.input_counts) do names[name] = true end
  for name in pairs(stats.output_counts) do names[name] = true end
  for name in pairs(names) do
    local a = stats.get_flow_count{name = name, category = "input", precision_index = one}
    local b = stats.get_flow_count{name = name, category = "output", precision_index = one}
    local c = stats.get_flow_count{name = name, category = "input", precision_index = ten}
    local d = stats.get_flow_count{name = name, category = "output", precision_index = ten}
    if a > 0 or b > 0 or c > 0 or d > 0 then
      out.flows[name] = {a, b, c, d, stats.input_counts[name] or 0, stats.output_counts[name] or 0}
    end
  end

  -- What the enemy destroyed of ours: all time and in the last ten minutes / hour.
  local enemy = game.forces.enemy
  local ek = enemy.get_kill_count_statistics(s)
  out.lost = {}
  for name, total in pairs(ek.input_counts) do
    local pr = prototypes.entity[name]
    if pr and pr.type ~= "tree" and pr.type ~= "simple-entity" and pr.type ~= "fish" then
      local m10 = ek.get_flow_count{name = name, category = "input", precision_index = ten, count = true}
      local h1 = ek.get_flow_count{name = name, category = "input",
        precision_index = defines.flow_precision_index.one_hour, count = true}
      out.lost[name] = {total, math.floor(m10 + 0.5), math.floor(h1 + 0.5)}
    end
  end
  out.evolution = enemy.get_evolution_factor(s)

  -- Enemies near our buildings (buildings reduced to 8x8 cells).
  local function nearest(x, y)
    local best, bd = nil, 1e18
    for _, c in pairs(cells) do
      local d = (c.x - x) ^ 2 + (c.y - y) ^ 2
      if d < bd then best, bd = c, d end
    end
    return best, math.sqrt(bd)
  end
  out.enemy_units, out.enemy_nests = {}, {}
  if ncells > 0 then
    local area = {{bx1 - 48, by1 - 48}, {bx2 + 48, by2 + 48}}
    local n = 0
    for _, u in pairs(s.find_entities_filtered{type = "unit", force = enemy, area = area}) do
      local c, d = nearest(u.position.x, u.position.y)
      if d < 40 and n < 60 then
        n = n + 1
        out.enemy_units[n] = {u.name, math.floor(u.position.x), math.floor(u.position.y), math.floor(d), c.x, c.y}
      end
    end
    local wide = {{bx1 - 160, by1 - 160}, {bx2 + 160, by2 + 160}}
    n = 0
    for _, u in pairs(s.find_entities_filtered{type = {"unit-spawner", "turret"}, force = enemy, area = wide}) do
      local c, d = nearest(u.position.x, u.position.y)
      if d < 120 and n < 200 then
        n = n + 1
        out.enemy_nests[n] = {u.name, math.floor(u.position.x), math.floor(u.position.y), math.floor(d), c.x, c.y}
      end
    end
  end
  rcon.print(helpers.table_to_json(out))
  return
end

-- scan ----------------------------------------------------------------------------------
-- A huge area makes the game walk every chunk of it (a minute-long stall): refuse it.
if not (A.x1 and A.x2 and A.y1 and A.y2) or A.x2 - A.x1 > 4000 or A.y2 - A.y1 > 4000 then
  rcon.print('{"error":"scan needs x1 x2 y1 y2 no more than 4000 tiles apart"}')
  return
end
local area = {{A.x1, A.y1}, {A.x2, A.y2}}
local out, recipes = {}, {}
local n = 0
local electric = {}
local function is_electric(e)
  local v = electric[e.name]
  if v == nil then
    v = e.prototype.electric_energy_source_prototype ~= nil
    electric[e.name] = v
  end
  return v
end
local function line_items(e)
  local c = {}
  for i = 1, e.get_max_transport_line_index() do
    local line = e.get_transport_line(i)
    if #line > 0 then
      local t = {}
      for _, st in pairs(line.get_contents()) do t[st.name] = (t[st.name] or 0) + st.count end
      c[tostring(i)] = t
    end
  end
  return next(c) and c or nil
end
for _, e in pairs(s.find_entities_filtered{force = f, area = area}) do
  local p = e.position
  -- An entity belongs to the strip its centre is in (the area test also catches overlaps).
  if not skip[e.type] and p.x >= A.x1 and p.x < A.x2 and p.y >= A.y1 and p.y < A.y2 then
    local t = e.type
    local r = {n = e.name, t = t, x = p.x, y = p.y, u = e.unit_number, st = status_name[e.status]}
    if e.health and e.max_health and e.max_health > 0 and e.health < e.max_health then
      r.hp = e.health / e.max_health
    end
    if is_electric(e) then
      r.en = e.electric_network_id or 0
      r.conn = e.is_connected_to_electric_network()
    elseif t == "electric-pole" then
      r.en = e.electric_network_id or 0
    end
    if e.supports_direction and e.direction ~= 0 then r.d = e.direction end
    if t == "transport-belt" or t == "underground-belt" or t == "splitter" then
      r.d = e.direction
      local o = {}
      for _, b in pairs(e.belt_neighbours.outputs) do o[#o + 1] = b.unit_number end
      if t == "underground-belt" then
        r.ug = e.belt_to_ground_type
        local pair = e.underground_belt_neighbour
        if pair then
          r.pair = pair.unit_number
          if r.ug == "input" then o[#o + 1] = pair.unit_number end
        end
      end
      if #o > 0 then r.o = o end
      r.c = line_items(e)
      if t == "splitter" then
        if e.splitter_filter then r.filter = e.splitter_filter.name end
        if e.splitter_input_priority ~= "none" then r.ipri = e.splitter_input_priority end
        if e.splitter_output_priority ~= "none" then r.opri = e.splitter_output_priority end
      end
    elseif t == "inserter" then
      local a, b = e.pickup_position, e.drop_position
      r.pu, r.dp = {a.x, a.y}, {b.x, b.y}
      local pt, dt = e.pickup_target, e.drop_target
      if pt then r.pt = pt.unit_number or -1 end
      if dt then r.dt = dt.unit_number or -1 end
      if e.held_stack.valid_for_read then r.held = e.held_stack.name end
    elseif t == "assembling-machine" or t == "furnace" or t == "rocket-silo" then
      local rec = e.get_recipe()
      if not rec and t == "furnace" and e.previous_recipe then rec = e.previous_recipe.name end
      if rec then
        r.recipe = rec.name
        if not recipes[rec.name] then
          local q = {ing = {}, prod = {}, time = rec.energy}
          for _, i in pairs(rec.ingredients) do q.ing[i.name] = i.amount end
          for _, i in pairs(rec.products) do q.prod[i.name] = i.amount or 1 end
          recipes[rec.name] = q
        end
      end
      r.inp = bag(e.get_inventory(defines.inventory.crafter_input))
      r.outp = bag(e.get_output_inventory())
      if e.burner then r.fuel = bag(e.get_fuel_inventory()) or {} end
      r.done = e.products_finished
      r.cs = e.crafting_speed
      r.busy = e.is_crafting()
    elseif t == "lab" then
      r.inp = bag(e.get_inventory(defines.inventory.lab_input))
    elseif t == "mining-drill" then
      local mt, dt = e.mining_target, e.drop_target
      if mt then r.ore = mt.name end
      if dt then r.dt = dt.unit_number or -1 end
      r.dp = {e.drop_position.x, e.drop_position.y}
      local rad = e.prototype.mining_drill_radius or 2.49
      local left = 0
      for _, res in pairs(s.find_entities_filtered{type = "resource",
          area = {{p.x - rad, p.y - rad}, {p.x + rad, p.y + rad}}}) do
        left = left + res.amount
        if not r.ore then r.ore = res.name end
      end
      r.left = left
      if e.burner then r.fuel = bag(e.get_fuel_inventory()) or {} end
    elseif t == "boiler" then
      r.fuel = bag(e.get_fuel_inventory()) or {}
      r.burning = e.burner and e.burner.currently_burning ~= nil
    elseif t == "generator" then
      r.gen = e.energy_generated_last_tick * 60
    elseif t == "container" or t == "logistic-container" then
      local inv = e.get_inventory(defines.inventory.chest)
      r.inv = bag(inv)
      r.slots, r.free = #inv, inv.count_empty_stacks()
      r.bar = inv.supports_bar() and (inv.get_bar() - 1) or #inv
    elseif t == "ammo-turret" then
      local inv = e.get_inventory(defines.inventory.turret_ammo)
      r.ammo = inv and inv.get_item_count() or 0
    elseif t == "offshore-pump" or t == "pipe" or t == "pipe-to-ground" or t == "storage-tank" then
      for name, amount in pairs(e.get_fluid_contents()) do r.fluid, r.amount = name, amount end
    end
    n = n + 1
    out[n] = r
  end
end
rcon.print(helpers.table_to_json({e = out, r = recipes}))
