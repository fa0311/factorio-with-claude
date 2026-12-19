"""Map tags: place names on the map, so the operator and the user can name a place.

config/places.json gives each name the plans it stands for (the largest gives the position)
or an explicit position. `bin/tags sync` writes them as chart tags of the player force, as a
player would by clicking the map: a place gets its tag only when something of ours stands
within 12 tiles (one bounded count per place), tags this tool wrote earlier and that are no
longer wanted are removed, nobody else's tag is touched. `bin/tags list` prints name, x, y;
`bin/tags where NAME` prints one position (for bin/look).
"""
import json
import sys

from . import rcon
from .paths import ROOT

PLACES = ROOT / "config" / "places.json"
PLANS = ROOT / "plans"


def places():
    """[(name, x, y)] for every place whose position is known."""
    out = []
    for name, spec in json.loads(PLACES.read_text(encoding="utf-8"))["places"].items():
        if "pos" in spec:
            out.append((name, float(spec["pos"][0]), float(spec["pos"][1])))
            continue
        best = None
        for plan in spec.get("plans", []):
            try:
                ents = json.loads((PLANS / f"{plan}.json").read_text(encoding="utf-8"))["entities"]
            except (OSError, ValueError, KeyError):
                continue
            if ents and (best is None or len(ents) > len(best)):
                best = ents
        if best:
            x = sum(e["x"] for e in best) / len(best)
            y = sum(e["y"] for e in best) / len(best)
            # the tag sits on a real piece of the plan: the one nearest the middle
            e = min(best, key=lambda e: (e["x"] - x) ** 2 + (e["y"] - y) ** 2)
            out.append((name, e["x"], e["y"]))
    return out


LUA = r'''
local want = helpers.json_to_table([==[%s]==])
storage.claude = storage.claude or {}
local mine = storage.claude.tags or {}
local force, surface = game.forces.player, game.surfaces[1]
local kept, out = {}, {added = 0, removed = 0, kept = 0, absent = 0, uncharted = 0}
local wanted = {}
for _, p in ipairs(want) do wanted[p[1]] = p end
for name, pos in pairs(mine) do
  local p = wanted[name]
  local same = p and math.abs(p[2] - pos.x) < 1 and math.abs(p[3] - pos.y) < 1
  local found
  for _, t in pairs(force.find_chart_tags(surface, {{pos.x - 2, pos.y - 2}, {pos.x + 2, pos.y + 2}})) do
    if t.text == name then found = t end
  end
  if found and same then kept[name] = pos; out.kept = out.kept + 1
  elseif found then found.destroy(); out.removed = out.removed + 1 end
end
for _, p in ipairs(want) do
  local name, x, y = p[1], p[2], p[3]
  if not kept[name] then
    local n = surface.count_entities_filtered{area = {{x - 12, y - 12}, {x + 12, y + 12}}, force = force, limit = 1}
    if n == 0 then out.absent = out.absent + 1
    else
      local tag = force.add_chart_tag(surface, {position = {x, y}, text = name})
      if tag then kept[name] = {x = tag.position.x, y = tag.position.y}; out.added = out.added + 1
      else out.uncharted = out.uncharted + 1 end
    end
  end
end
storage.claude.tags = kept
rcon.print(helpers.table_to_json(out))
'''


def sync():
    want = [[n, x, y] for n, x, y in places()]
    return json.loads(rcon.lua(LUA % json.dumps(want, ensure_ascii=False)))


def main():
    args = sys.argv[1:]
    cmd = args[0] if args else "list"
    if cmd == "sync":
        print(sync())
    elif cmd == "where" and len(args) > 1:
        for n, x, y in places():
            if n == args[1]:
                print(f"{x:.0f} {y:.0f}")
                return
        raise SystemExit(f"tags: no place named {args[1]}")
    else:
        for n, x, y in places():
            print(f"{n}\t{x:.0f}\t{y:.0f}")
