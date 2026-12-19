-- Read-only: recipes (with item/fluid kinds), machine, belt, inserter, lab and drill stats for bin/ratio.
local f = game.forces.player
local recipes = {}
for name, r in pairs(f.recipes) do
  local p = r.prototype
  local ing, out = {}, {}
  for _, i in pairs(p.ingredients) do ing[#ing + 1] = {i.name, i.amount, i.type} end
  for _, i in pairs(p.products) do
    local amount = i.amount or (i.amount_min + i.amount_max) / 2
    out[#out + 1] = {i.name, amount * (i.probability or 1), i.type}
  end
  recipes[name] = {ingredients = ing, products = out, seconds = p.energy,
                   categories = p.categories, enabled = r.enabled, hidden = p.hidden}
end
local function electric(e)
  local s = e.electric_energy_source_prototype
  return s and s.drain * 60 or 0
end
local machines = {}
for _, n in pairs{"assembling-machine-1", "assembling-machine-2", "assembling-machine-3",
                  "chemical-plant", "oil-refinery", "stone-furnace", "steel-furnace",
                  "electric-furnace", "rocket-silo", "centrifuge"} do
  local e = prototypes.entity[n]
  if e then
    machines[n] = {speed = e.get_crafting_speed(), watts = e.get_max_energy_usage() * 60,
                   drain = electric(e), burner = e.burner_prototype ~= nil,
                   categories = e.crafting_categories, modules = e.module_inventory_size or 0}
  end
end
local lab = prototypes.entity.lab
machines.lab = {speed = lab.get_researching_speed(), watts = lab.get_max_energy_usage() * 60,
                drain = electric(lab), modules = lab.module_inventory_size or 0}
local drill = prototypes.entity["electric-mining-drill"]
machines["electric-mining-drill"] = {speed = drill.mining_speed, watts = drill.get_max_energy_usage() * 60}
local pump = prototypes.entity.pumpjack
machines.pumpjack = {speed = pump.mining_speed, watts = pump.get_max_energy_usage() * 60}
local belts = {}
for _, n in pairs{"transport-belt", "fast-transport-belt", "express-transport-belt"} do
  local e = prototypes.entity[n]
  if e then belts[n] = e.belt_speed end
end
local inserters = {}
for _, n in pairs{"burner-inserter", "inserter", "long-handed-inserter", "fast-inserter", "bulk-inserter"} do
  local e = prototypes.entity[n]
  if e then inserters[n] = {rotation = e.get_inserter_rotation_speed(), stack_bonus = e.inserter_stack_size_bonus} end
end
local mining = {}
for _, n in pairs{"iron-ore", "copper-ore", "stone", "coal", "crude-oil"} do
  mining[n] = prototypes.entity[n].mineable_properties.mining_time
end
local engine, boiler = prototypes.entity["steam-engine"], prototypes.entity.boiler
rcon.print(helpers.table_to_json{
  recipes = recipes, machines = machines, belts = belts, inserters = inserters, mining = mining,
  force = {lab_speed = f.laboratory_speed_modifier, lab_productivity = f.laboratory_productivity_bonus,
           mining_productivity = f.mining_drill_productivity_bonus,
           inserter_stack = f.inserter_stack_size_bonus},
  steam_engine_watts = engine.get_max_power_output() * 60,
  boiler_watts = boiler.get_max_energy_usage() * 60,
  coal_joules = prototypes.item.coal.fuel_value,
  silo_parts = prototypes.entity["rocket-silo"].rocket_parts_required,
  tick = game.tick,
})
