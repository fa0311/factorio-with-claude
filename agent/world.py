"""A local copy of the map in SQLite, so layouts can be planned without asking the game.

  bin/world scan                 copy every charted chunk into runtime/world.db
  bin/world scan X1 Y1 X2 Y2     refresh only that area
  bin/world patches              resource patches: kind, tiles, amount, bounding box
  bin/world map X1 Y1 X2 Y2      draw an area as text

Tables: resource(x, y, name, amount) one row per ore tile; water(x, y) tiles nothing can be
built on; entity(name, type, x, y, dir, force, x1, y1, x2, y2) everything else that stands.
`World` wraps the queries the layout generators need.
"""
import sqlite3
import sys
from collections import defaultdict

from . import rcon
from .paths import RUNTIME

DB = RUNTIME / "world.db"
ORE_GLYPH = {"iron-ore": "i", "copper-ore": "c", "coal": "k", "stone": "s", "crude-oil": "O", "uranium-ore": "u"}

SCHEMA = """
create table if not exists resource(x int, y int, name text, amount int, primary key (x, y));
create table if not exists water(x int, y int, primary key (x, y));
create table if not exists entity(name text, type text, x real, y real, dir int, force text,
                                  x1 real, y1 real, x2 real, y2 real);
create index if not exists entity_xy on entity(x, y);
create table if not exists meta(key text primary key, value text);
"""

# One chunk column per command keeps each reply small.
SCAN = r'''
local s, f = game.surfaces[1], game.forces.player
local x1, y1, x2, y2 = %d, %d, %d, %d
local out = {}
for _, e in pairs(s.find_entities_filtered{area = {{x1, y1}, {x2, y2}}}) do
  local p = e.position
  if p.x >= x1 and p.x < x2 and p.y >= y1 and p.y < y2 then
    if e.type == "resource" then
      out[#out + 1] = "r " .. e.name .. " " .. math.floor(p.x) .. " " .. math.floor(p.y) .. " " .. e.amount
    elseif e.type ~= "character" and e.type ~= "item-entity" and e.type ~= "fish"
        and e.type ~= "unit" and e.type ~= "corpse" and e.type ~= "smoke-with-trigger" then
      local b = e.bounding_box
      out[#out + 1] = string.format("e %%s %%s %%.2f %%.2f %%d %%s %%.2f %%.2f %%.2f %%.2f",
        e.name, e.type, p.x, p.y, e.direction, e.force.name,
        b.left_top.x, b.left_top.y, b.right_bottom.x, b.right_bottom.y)
    end
  end
end
for _, t in pairs(s.find_tiles_filtered{area = {{x1, y1}, {x2, y2}}, collision_mask = "water_tile"}) do
  out[#out + 1] = "w " .. t.position.x .. " " .. t.position.y
end
rcon.print(table.concat(out, "\n"))
'''

CHARTED = r'''
local s, f = game.surfaces[1], game.forces.player
local out = {}
for c in s.get_chunks() do
  if f.is_chunk_charted(s, c) then out[#out + 1] = c.x .. " " .. c.y end
end
rcon.print(table.concat(out, "\n"))
'''


def connect():
    db = sqlite3.connect(DB)
    db.executescript(SCHEMA)
    return db


def scan_area(db, x1, y1, x2, y2):
    """Replace what the database knows about [x1,x2) x [y1,y2)."""
    lines = rcon.lua(SCAN % (x1, y1, x2, y2), timeout=120).split("\n")
    db.execute("delete from resource where x >= ? and x < ? and y >= ? and y < ?", (x1, x2, y1, y2))
    db.execute("delete from water where x >= ? and x < ? and y >= ? and y < ?", (x1, x2, y1, y2))
    db.execute("delete from entity where x >= ? and x < ? and y >= ? and y < ?", (x1, x2, y1, y2))
    for line in lines:
        p = line.split(" ")
        if p[0] == "r":
            db.execute("insert or replace into resource values (?, ?, ?, ?)", (int(p[2]), int(p[3]), p[1], int(p[4])))
        elif p[0] == "w":
            db.execute("insert or replace into water values (?, ?)", (int(p[1]), int(p[2])))
        elif p[0] == "e":
            db.execute("insert into entity values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (p[1], p[2], float(p[3]), float(p[4]), int(p[5]), p[6], *map(float, p[7:11])))
    db.commit()


def scan(area=None):
    db = connect()
    if area:
        x1, y1, x2, y2 = area
        step = 64
        for x in range(x1, x2, step):
            scan_area(db, x, y1, min(x + step, x2), y2)
    else:
        chunks = [tuple(map(int, line.split())) for line in rcon.lua(CHARTED).split("\n") if line.strip()]
        columns = defaultdict(list)
        for cx, cy in chunks:
            columns[cx].append(cy)
        for cx, ys in sorted(columns.items()):
            scan_area(db, cx * 32, min(ys) * 32, cx * 32 + 32, max(ys) * 32 + 32)
    db.execute("insert or replace into meta values ('tick', ?)", (rcon.lua("rcon.print(game.tick)").strip(),))
    db.commit()
    return db


class World:
    """Read-only view of the database for planning."""

    def __init__(self):
        self.db = connect()
        self.ore = {(x, y): (name, amount) for x, y, name, amount in self.db.execute("select * from resource")}
        self.water = {(x, y) for x, y in self.db.execute("select * from water")}
        self.solid = {}  # tile -> entity name
        self.wild = set()  # tiles under trees and rocks: a builder can clear those
        for name, kind, x1, y1, x2, y2 in self.db.execute("select name, type, x1, y1, x2, y2 from entity"):
            for tx in range(int(x1 // 1), int(-(-x2 // 1))):
                for ty in range(int(y1 // 1), int(-(-y2 // 1))):
                    self.solid[(tx, ty)] = name
                    if kind in ("tree", "simple-entity"):
                        self.wild.add((tx, ty))

    def free(self, x, y):
        """Nothing stands on this tile and it is land (ore underneath is fine)."""
        return (x, y) not in self.water and (x, y) not in self.solid

    def buildable(self, x, y):
        """Free, or only a tree or rock in the way."""
        return (x, y) not in self.water and ((x, y) not in self.solid or (x, y) in self.wild)

    def free_box(self, x1, y1, x2, y2):
        return all(self.free(x, y) for x in range(x1, x2) for y in range(y1, y2))

    def patches(self):
        """Group ore tiles into patches: [{name, tiles, amount, box, set}]"""
        todo, out = set(self.ore), []
        while todo:
            start = todo.pop()
            name = self.ore[start][0]
            group, frontier = {start}, [start]
            while frontier:
                x, y = frontier.pop()
                for dx in (-2, -1, 0, 1, 2):
                    for dy in (-2, -1, 0, 1, 2):
                        n = (x + dx, y + dy)
                        if n in todo and self.ore[n][0] == name:
                            todo.discard(n)
                            group.add(n)
                            frontier.append(n)
            xs, ys = [p[0] for p in group], [p[1] for p in group]
            out.append({"name": name, "tiles": len(group), "amount": sum(self.ore[p][1] for p in group),
                        "box": (min(xs), min(ys), max(xs) + 1, max(ys) + 1), "set": group})
        return sorted(out, key=lambda p: -p["amount"])

    def patch_at(self, x, y):
        best = min(self.patches(), key=lambda p: min((px - x) ** 2 + (py - y) ** 2 for px, py in p["set"]))
        return best

    def draw(self, x1, y1, x2, y2, marks=None):
        """Text picture: i iron, c copper, k coal, s stone, O oil, ~ water, T tree,
        # other entities; marks override."""
        marks = marks or {}
        rows = []
        for y in range(y1, y2):
            row = []
            for x in range(x1, x2):
                if (x, y) in marks:
                    row.append(marks[(x, y)])
                elif (x, y) in self.solid:
                    n = self.solid[(x, y)]
                    row.append("T" if n.startswith("tree") or n.startswith("dead") or n.startswith("dry") else "#")
                elif (x, y) in self.water:
                    row.append("~")
                elif (x, y) in self.ore:
                    row.append(ORE_GLYPH.get(self.ore[(x, y)][0], "?"))
                else:
                    row.append(".")
            rows.append(f"{y:5} " + "".join(row))
        return f"      x={x1}..{x2 - 1}\n" + "\n".join(rows)


def main():
    args = sys.argv[1:]
    if not args:
        sys.exit(__doc__)
    if args[0] == "scan":
        db = scan(tuple(map(int, args[1:5])) if len(args) >= 5 else None)
        print({t: db.execute(f"select count(*) from {t}").fetchone()[0] for t in ("resource", "water", "entity")})
    elif args[0] == "patches":
        for p in World().patches():
            if p["tiles"] >= 20:
                print(f"{p['name']:12} {p['tiles']:5} tiles {p['amount']:9,}  box {p['box']}")
    elif args[0] == "map":
        print(World().draw(*map(int, args[1:5])))
    else:
        sys.exit(__doc__)
