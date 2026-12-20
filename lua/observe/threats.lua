-- Threat picture for agent/threat.py, one JSON reply. Read-only and cheap (run every minute).
-- Evolution, enemy nests by distance from our nearest building, where the pollution cloud
-- stands against each nest, recent losses, our turrets and their ammunition.
local s = game.surfaces[1]
local enemy, us = game.forces.enemy, game.forces.player
local RANGE = 700        -- nests further than this from spawn are left out
local CELL = 8           -- our buildings are reduced to 8x8 cells for distance tests
local out = {tick = game.tick}

out.evolution = {
  total = enemy.get_evolution_factor(s),
  time = enemy.get_evolution_factor_by_time(s),
  pollution = enemy.get_evolution_factor_by_pollution(s),
  spawners = enemy.get_evolution_factor_by_killing_spawners(s),
}
local m = game.map_settings
out.settings = {
  time_factor = m.enemy_evolution.time_factor,
  pollution_factor = m.enemy_evolution.pollution_factor,
  destroy_factor = m.enemy_evolution.destroy_factor,
  expansion = m.enemy_expansion.enabled,
  expansion_cooldown = {m.enemy_expansion.min_expansion_cooldown, m.enemy_expansion.max_expansion_cooldown},
  expansion_distance = m.enemy_expansion.max_expansion_distance,
  peaceful = s.peaceful_mode,
}

-- Our buildings and the nests come from world.db (agent/threat.py ground()): the caller puts
-- `local IN = {box = {x1, y1, x2, y2}, nests = {{x, y}, ...}}` in front of this file. Walking
-- every entity of ours here (60,000 in a 1400x1400 search) and testing every biter against
-- every cell froze the game for 3-4.5 s a minute on 2026-12-21.
local AREA = {{-RANGE, -RANGE}, {RANGE, RANGE}}  -- every search is bounded (rule for live RCON)
local bx1, by1, bx2, by2 = IN.box[1], IN.box[2], IN.box[3], IN.box[4]

-- The nests nearest our buildings: what only the game knows about each.
local nests = {}
for i, q in pairs(IN.nests) do
  local n = {i = i, x = q[1], y = q[2]}
  n.spawners = s.count_entities_filtered{type = "unit-spawner", force = enemy, position = {n.x, n.y}, radius = 34}
  n.worms = s.count_entities_filtered{type = "turret", force = enemy, position = {n.x, n.y}, radius = 30}
  n.units = s.count_entities_filtered{type = "unit", force = enemy, position = {n.x, n.y}, radius = 40}
  n.pollution = s.get_pollution{n.x, n.y}
  -- How far (in chunks) the nearest polluted chunk is from the nest's chunk.
  local cx, cy = math.floor(n.x / 32), math.floor(n.y / 32)
  local gap = 99
  for r = 0, 6 do
    for dx = -r, r do
      for dy = -r, r do
        if (math.abs(dx) == r or math.abs(dy) == r) and s.get_pollution{(cx + dx) * 32 + 16, (cy + dy) * 32 + 16} > 0 then
          gap = r break
        end
      end
      if gap < 99 then break end
    end
    if gap < 99 then break end
  end
  n.cloud_gap = gap
  nests[#nests + 1] = n
end
out.nests = nests

-- Pollution: production rate, the cloud, what spawners have absorbed (each absorption = attackers).
local ps = game.get_pollution_statistics(s)
local rate = 0
for name, _ in pairs(ps.input_counts) do
  rate = rate + ps.get_flow_count{name = name, category = "input", precision_index = defines.flow_precision_index.ten_minutes}
end
local absorbed = 0
for _, name in pairs{"biter-spawner", "spitter-spawner"} do absorbed = absorbed + (ps.output_counts[name] or 0) end
-- The cloud: every generated chunk once (one get_pollution each; 20 ms for 8900 chunks on
-- 2026-12-19). A walk outward from our buildings cost as much and missed the clouds of the
-- outposts, so the loop stays; it grows with the explored map, not with a search area.
local chunks, reach = 0, 0
for c in s.get_chunks() do
  local v = s.get_pollution{c.x * 32 + 16, c.y * 32 + 16}
  if v > 0 then
    chunks = chunks + 1
    local d = math.sqrt((c.x * 32 + 16) ^ 2 + (c.y * 32 + 16) ^ 2)
    if d > reach then reach = d end
  end
end
out.pollution = {per_minute = rate, total = s.get_total_pollution(), chunks = chunks, reach = reach,
  absorbed_by_spawners = absorbed}

-- Losses: what the enemy killed of ours, and what we killed of theirs.
local function counts(stats, category, window)
  local t = {}
  local all = category == "input" and stats.input_counts or stats.output_counts
  for name, total in pairs(all) do
    local recent = stats.get_flow_count{name = name, category = category,
      precision_index = defines.flow_precision_index[window], count = true}
    if not name:find("^tree") and not name:find("^dead") and not name:find("^dry") then
      t[name] = {total = total, recent = math.floor(recent + 0.5)}
    end
  end
  return t
end
local ek = enemy.get_kill_count_statistics(s)
out.lost = counts(ek, "input", "one_hour")    -- killed by the enemy: ours
out.killed = counts(ek, "output", "one_hour") -- enemy losses

-- Our turrets and their ammunition; enemy units near our buildings.
local turrets = {}
for _, t in pairs(s.find_entities_filtered{force = us, type = {"ammo-turret", "electric-turret"}, area = AREA}) do
  local ammo = 0
  local inv = t.get_inventory(defines.inventory.turret_ammo)
  if inv then ammo = inv.get_item_count() end
  turrets[#turrets + 1] = {name = t.name, x = t.position.x, y = t.position.y, ammo = ammo,
    health = t.health / t.max_health}
end
out.turrets = turrets
-- Enemy units inside the box of our buildings, counted per 8x8 cell; which of them stand
-- within 24 tiles of a building is decided by the caller, who has the buildings.
local near, seen = {}, {}
if bx1 < bx2 then
  for _, u in pairs(s.find_entities_filtered{type = "unit", force = enemy,
      area = {{bx1 - 32, by1 - 32}, {bx2 + 32, by2 + 32}}}) do
    local p = u.position
    local k = math.floor(p.x / CELL) .. ":" .. math.floor(p.y / CELL)
    local c = seen[k]
    if not c then
      c = {x = math.floor(p.x), y = math.floor(p.y), name = u.name, n = 0}
      seen[k] = c
      near[#near + 1] = c
    end
    c.n = c.n + 1
  end
end
out.units_in_box = near
out.radars = s.count_entities_filtered{area = AREA, force = us, type = "radar"}
rcon.print(helpers.table_to_json(out))
