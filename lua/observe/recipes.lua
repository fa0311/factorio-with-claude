-- Read-only: every recipe of the player force plus the machine stats the planner needs, as JSON.
local recipes = {}
for name, r in pairs(game.forces.player.recipes) do
  local p = r.prototype
  local ing, out = {}, {}
  for _, i in pairs(p.ingredients) do ing[#ing + 1] = {i.name, i.amount} end
  for _, i in pairs(p.products) do
    local amount = i.amount or (i.amount_min + i.amount_max) / 2
    out[#out + 1] = {i.name, amount * (i.probability or 1)}
  end
  recipes[name] = {ingredients = ing, products = out, seconds = p.energy,
                   categories = p.categories, enabled = r.enabled, hidden = p.hidden}
end
local machines = {}
for _, n in pairs{"assembling-machine-1", "assembling-machine-2", "assembling-machine-3",
                  "chemical-plant", "oil-refinery", "stone-furnace", "steel-furnace",
                  "electric-furnace", "rocket-silo", "lab"} do
  local e = prototypes.entity[n]
  machines[n] = {speed = e.get_crafting_speed and e.get_crafting_speed() or 1,
                 watts = (e.get_max_energy_usage() or 0) * 60, categories = e.crafting_categories}
end
machines.lab.speed = prototypes.entity.lab.get_researching_speed()
local drill = prototypes.entity["electric-mining-drill"]
machines["electric-mining-drill"] = {speed = drill.mining_speed, watts = drill.get_max_energy_usage() * 60}
local mining = {}
for _, n in pairs{"iron-ore", "copper-ore", "stone", "coal"} do
  mining[n] = prototypes.entity[n].mineable_properties.mining_time
end
rcon.print(helpers.table_to_json{recipes = recipes, machines = machines, mining = mining,
  steam_engine_watts = prototypes.entity["steam-engine"].get_max_power_output() * 60,
  solar_watts = prototypes.entity["solar-panel"].get_max_energy_production() * 60,
  coal_joules = prototypes.item.coal.fuel_value})
