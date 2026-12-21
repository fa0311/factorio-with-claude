-- World: the read-only queries agent/world.py makes to keep runtime/world.db fresh.
--
-- Loaded once (bin/crew load world), so each call sends a few bytes: the same 5 kB of Lua sent
-- with every call took 300 ms to reach the game (a console command travels as an input action
-- and long ones take several ticks), and the map scan sends one call per 32 x 256 block.
-- agent/world.py sends this file inline when the module is not loaded (a fresh server).
-- Nothing here changes the game (the journal below only keeps notes in storage and registers
-- entities for their destroy event), and every search is bounded by the area it is given.
--
--   live(args)              one strip of the base box: machines, chest and turret contents,
--                           generators; the workers' inventories; flows, power and research
--                           when args.sample. args = {area, box, gen?, net?, sample, all_gens}
--   scan(x1, y1, x2, y2)    every entity, ore tile and water tile whose position is in the block
--   drain(max)              the journal: what was built, removed or turned since the last call
--   touch(entity)           a script changed the entity: write its row down again
--
-- Each returns lines of text after a first line "ok" (one line per row, as world.py reads them).
local M = {}

M.version = function() return 2 end

-- Journal ---------------------------------------------------------------------------------
-- What is built, removed or turned is written down when it happens and agent/world.py takes
-- the lines away every few seconds (drain), so runtime/world.db follows the game without
-- searching the map. Until 2026-12-20 the whole base was scanned block by block every two
-- minutes (about half of the director's time, 0.3 s of server time for a dense block).
--   + NAME TYPE X Y DIR FORCE X1 Y1 X2 Y2   stands now (built, revived, turned, seen by a scan)
--   - NAME X Y                              gone
--   o X Y                                   ore tile used up
-- Removals come from on_object_destroyed: every entity of ours or the enemy's that is built
-- or met by scan() is registered, so any way of going (shot, mined by a worker, a robot, a
-- script) is noticed. Trees and rocks are not registered; their death and mining events are
-- written down where the game raises them.
local JOURNAL_MAX = 50000   -- lines kept when nobody drains; beyond it the journal is dropped and
                            -- drain says "lost": world.py scans the base again
local JSKIP = {character = true, ["item-entity"] = true, fish = true, unit = true, corpse = true,
  ["smoke-with-trigger"] = true, ["character-corpse"] = true, projectile = true, stream = true,
  fire = true, explosion = true, ["combat-robot"] = true, ["construction-robot"] = true,
  ["logistic-robot"] = true, car = true, locomotive = true, ["cargo-wagon"] = true,
  ["fluid-wagon"] = true, ["artillery-wagon"] = true, ["spider-vehicle"] = true}

local function jstate()
  storage.claude = storage.claude or {}
  local w = storage.claude.world
  if not w then
    w = {j = {}, first = 1, last = 0, reg = {}, at = {}, tracked = 0, lost = false}
    storage.claude.world = w
  end
  return w
end

local function note(w, line)
  if w.last - w.first >= JOURNAL_MAX then w.j, w.first, w.last, w.lost = {}, 1, 0, true end
  w.last = w.last + 1
  w.j[w.last] = line
end

local function key_of(e)
  local p = e.position
  return string.format("%s %.2f %.2f", e.name, p.x, p.y)
end

local function row_of(e)
  local p, b = e.position, e.bounding_box
  return string.format("%s %s %.2f %.2f %d %s %.2f %.2f %.2f %.2f", e.name, e.type, p.x, p.y, e.direction,
    e.force.name, b.left_top.x, b.left_top.y, b.right_bottom.x, b.right_bottom.y)
end

-- Register e for on_object_destroyed under its key. An older registration of the key (the
-- same thing rebuilt on the spot before the old one's event came) is forgotten.
local function track(w, e, k)
  local old = w.at[k]
  local n = script.register_on_object_destroyed(e)
  if old and old ~= n then w.reg[old] = nil elseif not old then w.tracked = w.tracked + 1 end
  w.reg[n], w.at[k] = k, n
end

local function stands(event)
  local e = event.entity or event.destination
  if not (e and e.valid) or JSKIP[e.type] then return end
  local w = jstate()
  local force = e.force.name
  if force == "player" or force == "enemy" then track(w, e, key_of(e)) end
  note(w, "+ " .. row_of(e))
end

-- An entity that is not registered (a tree, a rock) is leaving: write it down here.
local function leaves(event)
  local e = event.entity
  if not (e and e.valid) or JSKIP[e.type] or e.type == "resource" then return end
  local w = jstate()
  local k = key_of(e)
  if not w.at[k] then note(w, "- " .. k) end
end

M.events = {
  [defines.events.on_built_entity] = stands,
  [defines.events.on_robot_built_entity] = stands,
  [defines.events.script_raised_built] = stands,
  [defines.events.script_raised_revive] = stands,
  [defines.events.on_entity_cloned] = stands,
  [defines.events.on_biter_base_built] = stands,
  [defines.events.on_player_rotated_entity] = stands,
  [defines.events.on_entity_died] = leaves,
  [defines.events.on_player_mined_entity] = leaves,
  [defines.events.on_robot_mined_entity] = leaves,
  [defines.events.script_raised_destroy] = leaves,
  [defines.events.on_object_destroyed] = function(event)
    local w = jstate()
    local k = w.reg[event.registration_number]
    if not k then return end
    w.reg[event.registration_number] = nil
    if w.at[k] == event.registration_number then
      w.at[k] = nil
      w.tracked = w.tracked - 1
      note(w, "- " .. k)
    end
  end,
  [defines.events.on_resource_depleted] = function(event)
    local e = event.entity
    if e and e.valid then note(jstate(), "o " .. math.floor(e.position.x) .. " " .. math.floor(e.position.y)) end
  end,
}

-- touch(entity): a script turned it (crew's rotate): the row is written again.
M.touch = function(e)
  if e and e.valid then stands({entity = e}) end
  return "ok"
end

-- drain(max): "ok", then "fine|lost TICK WAITING TRACKED", then up to max journal lines, which
-- are taken out of the journal. "lost": lines were dropped since the last drain.
M.drain = function(max)
  local w = jstate()
  max = max or 4000
  local out, n = {"ok", ""}, 0
  while w.first <= w.last and n < max do
    out[#out + 1] = w.j[w.first]
    w.j[w.first] = nil
    w.first, n = w.first + 1, n + 1
  end
  if w.first > w.last then w.j, w.first, w.last = {}, 1, 0 end
  out[2] = (w.lost and "lost " or "fine ") .. game.tick .. " " .. (w.last - w.first + 1) .. " " .. w.tracked
  w.lost = false
  return table.concat(out, "\n")
end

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
  -- Networks joined through a closed power switch (a.gates: the switches' positions) share one
  -- statistics object, so the capacity that stands against power:used_kw is the sum of both sides.
  if a.sample and a.gates then
    for _, p in pairs(a.gates) do
      for _, sw in pairs(s.find_entities_filtered{position = p, radius = 2, type = "power-switch"}) do
        if sw.power_switch_state then
          local ids = {}
          for _, c in pairs(sw.get_wire_connectors(false)) do
            for _, k in pairs(c.connections) do
              local e = k.target.owner
              if e.valid and e.type == "electric-pole" then ids[#ids + 1] = e.electric_network_id end
            end
          end
          if #ids >= 2 then out[#out + 1] = string.format("j %d %d", ids[1], ids[2]) end
        end
      end
    end
  end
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
  local w = jstate()
  for _, e in pairs(s.find_entities_filtered{area = area}) do
    local p = e.position
    if p.x >= x1 and p.x < x2 and p.y >= y1 and p.y < y2 then
      if e.type == "resource" then
        out[#out + 1] = "r " .. e.name .. " " .. math.floor(p.x) .. " " .. math.floor(p.y) .. " " .. e.amount
      elseif not SKIP[e.type] then
        out[#out + 1] = "e " .. row_of(e)
        local force = e.force.name
        if (force == "player" or force == "enemy") and not JSKIP[e.type] then   -- the journal tells when it goes
          local k = key_of(e)
          if not w.at[k] then track(w, e, k) end
        end
      end
    end
  end
  for _, t in pairs(s.find_tiles_filtered{area = area, collision_mask = "water_tile"}) do
    out[#out + 1] = "w " .. t.position.x .. " " .. t.position.y
  end
  return table.concat(out, "\n")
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
if M.on_tick then M.on_tick = crash_guard("world", "on_tick", M.on_tick) end
if M.events then
  local names = {}
  for name, id in pairs(defines.events) do names[id] = name end
  for id, fn in pairs(M.events) do M.events[id] = crash_guard("world", names[id] or tostring(id), fn) end
end

return M
