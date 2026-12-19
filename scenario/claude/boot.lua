-- Hot-loadable module host, baked into the save's script.
--
-- Module source is stored in `storage`, which is part of the synchronised game state,
-- and is sent through the "claude" remote interface (a replicated console command).
-- Every peer therefore compiles identical code at the same tick, and a player who
-- joins later rebuilds the same modules in on_load. New behaviour can be shipped
-- without restarting the server or installing a mod on any client.
--
-- A module is a Lua chunk returning a table. Optional fields: on_tick(event),
-- events = {[defines.events.x] = handler}, and any functions to expose through
-- remote.call("claude", "call", module, fn, ...).
local modules = {}

local function compile(name, source)
  local chunk, err = load(source, "=claude/" .. name, "t")
  if not chunk then error(err) end
  modules[name] = chunk()
end

local function ensure_storage()
  storage.claude_source = storage.claude_source or {}
  storage.claude_order = storage.claude_order or {}
  storage.claude_buffer = storage.claude_buffer or {}
  storage.claude = storage.claude or {} -- module state lives here
end

local boot = {}

boot.on_load = function()
  if not storage.claude_order then return end
  for _, name in ipairs(storage.claude_order) do
    compile(name, storage.claude_source[name])
  end
end

-- Every event is routed to the modules, so a module can react to anything
-- without the save having to be re-baked.
local function dispatch(id, event)
  if not storage.claude_order then return end
  for _, name in ipairs(storage.claude_order) do
    local module = modules[name]
    if module then
      if id == defines.events.on_tick and module.on_tick then module.on_tick(event) end
      local handler = module.events and module.events[id]
      if handler then handler(event) end
    end
  end
end

boot.events = {}
for _, id in pairs(defines.events) do
  boot.events[id] = function(event) dispatch(id, event) end
end

boot.add_remote_interface = function()
  remote.add_interface("claude", {
    -- RCON packets are small, so source arrives in pieces: append(...) then commit(name).
    append = function(name, piece)
      ensure_storage()
      storage.claude_buffer[name] = (storage.claude_buffer[name] or "") .. piece
    end,
    commit = function(name)
      ensure_storage()
      local source = storage.claude_buffer[name]
      storage.claude_buffer[name] = nil
      compile(name, source) -- a syntax error leaves the previous version in place
      if not storage.claude_source[name] then table.insert(storage.claude_order, name) end
      storage.claude_source[name] = source
    end,
    call = function(name, fn, ...)
      return modules[name][fn](...)
    end,
  })
end

return boot
