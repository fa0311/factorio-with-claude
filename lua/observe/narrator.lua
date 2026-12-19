-- Read-only: what the stream narrator and HUD need, as JSON (agent/narrator.py).
-- The caller prepends `local ARG = {gens = {{x, y}, ...}, pole = {x, y}, plans = {name = {item = {x, y, x, y, ...}}}}`.
-- gens: a few generators of the main network (from the world database); pole: any one pole.
-- Nothing here searches without a bounded area: a search of the whole map for one generator took
-- 86 ms, and the machine and generator census of a heavy look 200-300 ms (docs/perf.md). The
-- machine statuses and the generating capacity come from the world database instead.
local s, f = game.surfaces[1], game.forces.player
local o = {tick = game.tick, played = game.ticks_played}
local LEGACY_AREA = {{-2000, -2000}, {2000, 2000}}  -- the legacy branches are bounded too

local function unlocks(t)
  local u = {}
  for _, e in pairs(t.prototype.effects) do
    if e.type == "unlock-recipe" then u[#u + 1] = e.recipe end
  end
  return u
end
o.unlocks, o.queue, o.researched = {}, {}, {}
local r = f.current_research
if r then
  o.research = {name = r.name, progress = f.research_progress}
  o.unlocks[r.name] = unlocks(r)
end
for _, t in pairs(f.research_queue) do
  o.queue[#o.queue + 1] = t.name
  o.unlocks[t.name] = unlocks(t)
end
for name, t in pairs(f.technologies) do
  if t.researched then o.researched[#o.researched + 1] = name end
end

-- Everything ever made, and how much of it per minute right now.
local stats = f.get_item_production_statistics(s)
o.made, o.flow = {}, {}
for name, n in pairs(stats.input_counts) do
  o.made[name] = n
  o.flow[name] = stats.get_flow_count{name = name, category = "input",
    precision_index = defines.flow_precision_index.one_minute}
end
o.fluids = f.get_fluid_production_statistics(s).input_counts

-- The main network: the pole next to a steam engine (any pole may stand alone, e.g. a radar's).
local pole
for _, g in ipairs(ARG.gens or {}) do
  pole = s.find_entities_filtered{type = "electric-pole", force = f, position = {g[1], g[2]}, radius = 9, limit = 1}[1]
  if pole then break end
end
if not pole and ARG.pole then
  pole = s.find_entities_filtered{type = "electric-pole", force = f, position = {ARG.pole[1], ARG.pole[2]}, radius = 1, limit = 1}[1]
end
if not ARG.gens then
  -- LEGACY: a caller that does not pass gens yet (agent/narrator.py before its db_power patch).
  -- Bounded by LEGACY_AREA but still a census of 4000 x 4000 tiles; delete this block together with the heavy block below once it is applied.
  for _, g in pairs(s.find_entities_filtered{area = LEGACY_AREA, type = "generator", force = f, limit = 8}) do
    pole = s.find_entities_filtered{type = "electric-pole", force = f, position = g.position, radius = 9, limit = 1}[1]
    if pole then break end
  end
  pole = pole or s.find_entities_filtered{area = LEGACY_AREA, type = "electric-pole", force = f, limit = 1}[1]
end
if pole then
  local p = pole.electric_network_statistics
  local made, used = 0, 0
  for name in pairs(p.output_counts) do
    made = made + p.get_flow_count{name = name, category = "output", precision_index = defines.flow_precision_index.five_seconds}
  end
  for name in pairs(p.input_counts) do
    used = used + p.get_flow_count{name = name, category = "input", precision_index = defines.flow_precision_index.five_seconds}
  end
  o.power = {used = used * 60 / 1000, made = made * 60 / 1000}  -- kW
end

o.rockets = f.rockets_launched

local k = f.get_kill_count_statistics(s)
o.kills, o.losses = k.input_counts, k.output_counts

if ARG.heavy and not ARG.gens then
  -- LEGACY (see above): the caller now takes statuses and capacity from the world database.
  local cap = 0
  for _, e in pairs(s.find_entities_filtered{area = LEGACY_AREA, force = f, type = {"generator", "solar-panel"}}) do
    cap = cap + e.prototype.get_max_energy_production(e.quality) * 60 / 1000
  end
  o.cap = cap
  local names = {}
  for key, v in pairs(defines.entity_status) do names[v] = key end
  o.status = {}
  for _, e in pairs(s.find_entities_filtered{area = LEGACY_AREA, force = f, type = {"mining-drill", "furnace", "assembling-machine", "lab", "inserter"}}) do
    local kind = o.status[e.name] or {}
    o.status[e.name] = kind
    local st = names[e.status] or "?"
    kind[st] = (kind[st] or 0) + 1
  end
end

-- How much of each plan stands.
o.plans = {}
for name, items in pairs(ARG.plans or {}) do
  local done, total = 0, 0
  for item, at in pairs(items) do
    local proto = prototypes.item[item]
    local result = proto and proto.place_result
    for i = 1, #at, 2 do
      total = total + 1
      if result and s.find_entities_filtered{name = result.name, position = {at[i], at[i + 1]}, limit = 1}[1] then
        done = done + 1
      end
    end
  end
  o.plans[name] = {done = done, total = total}
end
rcon.print(helpers.table_to_json(o))
