-- Trace a column or row of belt pieces: lua/observe/belt.lua is run with X1, Y1, X2, Y2 filled in.
local s = game.surfaces[1]
local x1, y1, x2, y2 = __ARGS__
local dx, dy = (x2 > x1 and 1 or x2 < x1 and -1 or 0), (y2 > y1 and 1 or y2 < y1 and -1 or 0)
local x, y = x1, y1
local out = {}
while true do
  local e = s.find_entities_filtered{position = {x + 0.5, y + 0.5}, type = {"transport-belt", "underground-belt", "splitter"}}[1]
  local line = x .. "," .. y .. " "
  if not e then
    local o = s.find_entities_filtered{position = {x + 0.5, y + 0.5}}[1]
    line = line .. "-- " .. (o and o.name or "")
  else
    line = line .. e.name .. " dir=" .. e.direction
    if e.type == "underground-belt" then
      line = line .. " " .. e.belt_to_ground_type
    end
    if e.type ~= "splitter" then
      local items = {}
      for i = 1, 2 do for _, st in pairs(e.get_transport_line(i).get_contents()) do items[#items + 1] = st.count .. " " .. st.name end end
      line = line .. " [" .. table.concat(items, ", ") .. "]"
    end
  end
  out[#out + 1] = line
  if x == x2 and y == y2 then break end
  x, y = x + dx, y + dy
end
rcon.print(table.concat(out, "\n"))
