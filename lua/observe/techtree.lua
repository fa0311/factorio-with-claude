-- Read-only: the player force's technologies, research state and win condition as JSON.
local f = game.forces.player
local techs = {}
for name, t in pairs(f.technologies) do
  local pre = {}
  for n in pairs(t.prerequisites) do pre[#pre + 1] = n end
  local ing = {}
  for _, i in pairs(t.research_unit_ingredients) do ing[i.name] = i.amount end
  local unlocks, mods = {}, {}
  for _, e in pairs(t.prototype.effects) do
    if e.type == "unlock-recipe" then unlocks[#unlocks + 1] = e.recipe
    else mods[#mods + 1] = e.type end
  end
  local trigger = t.prototype.research_trigger
  techs[name] = {
    researched = t.researched, enabled = t.enabled, hidden = t.prototype.hidden,
    prerequisites = pre, ingredients = ing,
    count = trigger and 0 or t.research_unit_count,
    seconds = t.research_unit_energy / 60,
    trigger = trigger, unlocks = unlocks, modifiers = mods,
  }
end
local queue = {}
for _, t in pairs(f.research_queue) do queue[#queue + 1] = t.name end
local silo = prototypes.entity["rocket-silo"]
local win = {
  silo_script = remote.interfaces["silo_script"] ~= nil,
  space_finish_script = remote.interfaces["space_finish_script"] ~= nil,
  space_age = script.active_mods["space-age"] ~= nil,
  base_version = script.active_mods["base"],
  rocket_parts_required = silo.rocket_parts_required,
  rocket_part_recipe = silo.fixed_recipe and silo.fixed_recipe.name,
}
if win.silo_script then win.no_victory = remote.call("silo_script", "get_no_victory") end
rcon.print(helpers.table_to_json{
  techs = techs, queue = queue,
  current = f.current_research and f.current_research.name,
  progress = f.research_progress, win = win,
})
