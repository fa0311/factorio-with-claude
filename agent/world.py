"""A local copy of the map in SQLite, so layouts can be planned without asking the game.

  bin/world scan                 refresh the base area (our entities' bounding box plus a margin)
  bin/world scan --all           copy every charted chunk into runtime/world.db
  bin/world scan X1 Y1 X2 Y2     refresh only that area
  bin/world sync                 refresh the live tables (machines, stocks) and add a sample of all flows
  bin/world static               refresh recipes and technologies
  bin/world sql 'select ...'     query the database
  bin/world patches              resource patches: kind, tiles, amount, bounding box
  bin/world map X1 Y1 X2 Y2      draw an area as text

Map tables (scan): resource(x, y, name, amount) one row per ore tile; water(x, y);
entity(name, type, x, y, dir, force, x1, y1, x2, y2) everything that stands.
Live tables (sync): machine(id, name, type, x, y, recipe, status, made); stock(x, y, holder,
item, count) for chests, turrets and workers; sample(time, tick, key, value) is the history,
keys made:ITEM / used:ITEM (per minute), power:used_kw, power:capacity_kw, research:progress,
evolution. Static tables: recipe, ingredient, product, tech. The director keeps all of it fresh:
`scan()` refreshes the base area every time and the whole charted map at most every 30 minutes;
every RCON call covers at most one 32 x 256 tile block. The base box is kept in meta 'base_box'
and also bounds the live sync.
`World` wraps the queries the layout generators need.
"""
import math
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
-- live state, replaced by every `sync`
create table if not exists machine(id int primary key, name text, type text, x real, y real, recipe text,
                                   status text, made int);
create table if not exists stock(x real, y real, holder text, item text, count int);
create index if not exists stock_item on stock(item);
-- history: one row per sync and key (flows per minute, power, research, counts)
create table if not exists sample(time int, tick int, key text, value real);
create index if not exists sample_key on sample(key, time);
-- what the game can make; refreshed by `static` (and when a research finishes)
create table if not exists recipe(name text primary key, category text, seconds real, enabled int);
create table if not exists ingredient(recipe text, item text, amount real, fluid int);
create table if not exists product(recipe text, item text, amount real, fluid int);
create table if not exists tech(name text primary key, researched int, units int, seconds real,
                                packs text, requires text, trigger text);
"""

# The live sync searches only the base box (AREA is prepended by sync_live).
LIVE = r'''
local s, f = game.surfaces[1], game.forces.player
local names = {}
for k, v in pairs(defines.entity_status) do names[v] = k end
local out = {}
for _, e in pairs(s.find_entities_filtered{area = AREA, force = f, type = {"mining-drill", "furnace", "assembling-machine",
    "lab", "generator", "boiler", "inserter", "rocket-silo", "ammo-turret", "electric-turret", "radar", "offshore-pump"}}) do
  local recipe = (e.type == "assembling-machine" or e.type == "furnace" or e.type == "rocket-silo") and e.get_recipe()
  out[#out + 1] = string.format("m %d %s %s %.1f %.1f %s %s %d", e.unit_number, e.name, e.type, e.position.x, e.position.y,
    recipe and recipe.name or "-", names[e.status] or "-", (e.type == "assembling-machine" or e.type == "furnace") and e.products_finished or 0)
end
for _, e in pairs(s.find_entities_filtered{area = AREA, force = f, type = {"container", "ammo-turret", "character"}}) do
  local inv = e.get_inventory(e.type == "container" and defines.inventory.chest or e.type == "character" and defines.inventory.character_main or defines.inventory.turret_ammo)
  if inv then
    for _, st in pairs(inv.get_contents()) do
      out[#out + 1] = string.format("c %.1f %.1f %s %s %d", e.position.x, e.position.y, e.name, st.name, st.count)
    end
  end
end
local minute = defines.flow_precision_index.one_minute
local items = f.get_item_production_statistics(s)
for name in pairs(items.input_counts) do
  out[#out + 1] = string.format("s made:%s %.2f", name, items.get_flow_count{name = name, category = "input", precision_index = minute})
end
for name in pairs(items.output_counts) do
  out[#out + 1] = string.format("s used:%s %.2f", name, items.get_flow_count{name = name, category = "output", precision_index = minute})
end
-- Power of the main network: the one with the most generator capacity (an arbitrary pole
-- found first was often on a small island: "0.2 of 39.6 MW" while the plant made 17 MW).
local nets, gens = {}, {}
for _, g in pairs(s.find_entities_filtered{area = AREA, force = f, type = "generator"}) do
  local id = g.electric_network_id
  if id then
    nets[id] = (nets[id] or 0) + g.prototype.get_max_power_output()
    gens[id] = gens[id] or g
  end
end
local main, cap = nil, 0
for id, c in pairs(nets) do if c > cap then main, cap = id, c end end
local pole
if main then
  for _, q in pairs(s.find_entities_filtered{position = gens[main].position, radius = 16, type = "electric-pole", force = f}) do
    if q.electric_network_id == main then pole = q break end
  end
end
if pole then
  local stats, used = pole.electric_network_statistics, 0
  for name in pairs(stats.input_counts) do
    used = used + stats.get_flow_count{name = name, category = "input", precision_index = defines.flow_precision_index.five_seconds}
  end
  out[#out + 1] = string.format("s power:used_kw %.1f", used * 60 / 1000)
  out[#out + 1] = string.format("s power:capacity_kw %.1f", cap * 60 / 1000)
end
out[#out + 1] = string.format("s research:progress %.4f", f.current_research and f.research_progress or 0)
out[#out + 1] = "s evolution " .. game.forces.enemy.get_evolution_factor(s)
out[#out + 1] = "r " .. (f.current_research and f.current_research.name or "-")
out[#out + 1] = "t " .. game.tick
rcon.print(table.concat(out, "\n"))
'''

STATIC = r'''
local f = game.forces.player
local out = {}
for name, r in pairs(f.recipes) do
  out[#out + 1] = string.format("R %s %s %.3f %d", name, select(2, next(r.prototype.categories)) or "crafting", r.energy, r.enabled and 1 or 0)
  for _, i in pairs(r.ingredients) do out[#out + 1] = string.format("I %s %s %s %d", name, i.name, i.amount, i.type == "fluid" and 1 or 0) end
  for _, p in pairs(r.products) do
    out[#out + 1] = string.format("P %s %s %s %d", name, p.name, (p.amount or ((p.amount_min + p.amount_max) / 2)) * (p.probability or 1), p.type == "fluid" and 1 or 0)
  end
end
for name, t in pairs(f.technologies) do
  local packs, req = {}, {}
  for _, i in pairs(t.research_unit_ingredients) do packs[#packs + 1] = i.name end
  for p in pairs(t.prerequisites) do req[#req + 1] = p end
  local trig = t.prototype.research_trigger
  out[#out + 1] = string.format("T %s %d %d %.1f %s %s %s", name, t.researched and 1 or 0, t.research_unit_count,
    t.research_unit_energy / 60, #packs > 0 and table.concat(packs, ",") or "-", #req > 0 and table.concat(req, ",") or "-",
    trig and trig.type or "-")
end
rcon.print(table.concat(out, "\n"))
'''

# One block of at most COLUMN x BLOCK tiles per command keeps each reply small.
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
    db = sqlite3.connect(DB, timeout=30)
    db.execute("pragma journal_mode = wal")  # readers (other tools, agents) never block the sync
    db.executescript(SCHEMA)
    return db


def sync_live(db):
    """Replace the live tables (machines, stocks) and append one sample of every flow."""
    import time
    x1, y1, x2, y2 = base_box(db) or FALLBACK_BOX
    area = f"local AREA = {{{{{x1}, {y1}}}, {{{x2}, {y2}}}}}\n"
    rows = [line.split(" ") for line in rcon.lua(area + LIVE, timeout=60).split("\n") if line]
    tick = next(int(r[1]) for r in rows if r[0] == "t")
    now = int(time.time())
    with db:
        db.execute("delete from machine")
        db.execute("delete from stock")
        for r in rows:
            if r[0] == "m":
                db.execute("insert or replace into machine values (?, ?, ?, ?, ?, ?, ?, ?)",
                           (int(r[1]), r[2], r[3], float(r[4]), float(r[5]), None if r[6] == "-" else r[6], r[7], int(r[8])))
            elif r[0] == "c":
                db.execute("insert into stock values (?, ?, ?, ?, ?)", (float(r[1]), float(r[2]), r[3], r[4], int(r[5])))
            elif r[0] == "s":
                db.execute("insert into sample values (?, ?, ?, ?)", (now, tick, r[1], float(r[2])))
            elif r[0] == "r":
                db.execute("insert or replace into meta values ('research', ?)", (r[1],))
        db.execute("insert or replace into meta values ('tick', ?)", (str(tick),))
        db.execute("insert or replace into meta values ('synced', ?)", (str(now),))
        db.execute("delete from sample where time < ?", (now - 48 * 3600,))
    return tick


def sync_static(db):
    """Recipes and technologies as the game has them now."""
    rows = [line.split(" ") for line in rcon.lua(STATIC, timeout=60).split("\n") if line]
    with db:
        for table in ("recipe", "ingredient", "product", "tech"):
            db.execute(f"delete from {table}")
        for r in rows:
            if r[0] == "R":
                db.execute("insert into recipe values (?, ?, ?, ?)", (r[1], r[2], float(r[3]), int(r[4])))
            elif r[0] in "IP":
                db.execute(f"insert into {'ingredient' if r[0] == 'I' else 'product'} values (?, ?, ?, ?)",
                           (r[1], r[2], float(r[3]), int(r[4])))
            elif r[0] == "T":
                db.execute("insert into tech values (?, ?, ?, ?, ?, ?, ?)", (r[1], int(r[2]), int(r[3]), float(r[4]), r[5], r[6], r[7]))
    return len(rows)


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


COLUMN, BLOCK = 32, 256      # the largest area one SCAN call covers
MARGIN = 64                  # tiles around our entities that count as base area
FULL_EVERY = 30 * 60         # seconds between scans of the whole charted map
MAX_SIDE = 4000              # never search an area larger than this a side
FALLBACK_BOX = (-700, -700, 700, 700)


def blocks(x1, y1, x2, y2):
    """Split [x1,x2) x [y1,y2) into blocks of at most COLUMN x BLOCK tiles."""
    for x in range(x1, x2, COLUMN):
        for y in range(y1, y2, BLOCK):
            yield x, y, min(x + COLUMN, x2), min(y + BLOCK, y2)


def charted_blocks(chunks):
    """Blocks covering the charted chunks: per chunk column, runs of charted chunks, cut to BLOCK."""
    columns = defaultdict(set)
    for cx, cy in chunks:
        columns[cx].add(cy)
    per = BLOCK // 32
    for cx, ys in sorted(columns.items()):
        ys = sorted(ys)
        start = prev = ys[0]
        for cy in ys[1:] + [None]:
            if cy is None or cy != prev + 1 or cy - start >= per:
                yield cx * 32, start * 32, cx * 32 + 32, (prev + 1) * 32
                start = cy
            prev = cy


def meta(db, key):
    row = db.execute("select value from meta where key = ?", (key,)).fetchone()
    return row and row[0]


def base_box(db):
    """The base area kept in meta 'base_box', (x1, y1, x2, y2), or None before the first scan."""
    value = meta(db, "base_box")
    return tuple(int(v) for v in value.split()) if value else None


def update_base_box(db, margin=MARGIN):
    """Bounding box of our entities (not characters) plus `margin`, capped at MAX_SIDE a side."""
    x1, y1, x2, y2 = db.execute("select min(x1), min(y1), max(x2), max(y2) from entity "
                                "where force = 'player' and type != 'character'").fetchone()
    if x1 is None:
        return None
    box = [math.floor(x1) - margin, math.floor(y1) - margin, math.ceil(x2) + margin, math.ceil(y2) + margin]
    for lo, hi in ((0, 2), (1, 3)):   # too wide: keep MAX_SIDE around the middle
        if box[hi] - box[lo] > MAX_SIDE:
            mid = (box[lo] + box[hi]) // 2
            box[lo], box[hi] = mid - MAX_SIDE // 2, mid + MAX_SIDE // 2
    db.execute("insert or replace into meta values ('base_box', ?)", (" ".join(map(str, box)),))
    db.commit()
    return tuple(box)


def scan(area=None, full=None):
    """Refresh the map tables.
    area=(x1, y1, x2, y2): only that area.
    Otherwise the base area (see base_box), and the whole charted map too when full=True, or
    when full is None (the director's call) and the last full scan is FULL_EVERY old or there is
    no base box yet. full=False never scans the whole map."""
    import time
    db = connect()
    now = int(time.time())
    if area:
        for b in blocks(*area):
            scan_area(db, *b)
    else:
        box = base_box(db) or update_base_box(db)
        if full is None:
            full = box is None or now - int(meta(db, "full_scanned") or 0) >= FULL_EVERY
        if full:
            chunks = [tuple(map(int, line.split())) for line in rcon.lua(CHARTED).split("\n") if line.strip()]
            for b in charted_blocks(chunks):
                scan_area(db, *b)
            db.execute("insert or replace into meta values ('full_scanned', ?)", (str(now),))
        else:
            for b in blocks(*box):
                scan_area(db, *b)
    update_base_box(db)
    db.execute("insert or replace into meta values ('scanned', ?)", (rcon.lua("rcon.print(game.tick)").strip(),))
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
        rest = [a for a in args[1:] if a != "--all"]
        if len(rest) >= 4:
            db = scan(tuple(map(int, rest[:4])))
        else:
            db = scan(full="--all" in args)
        print({t: db.execute(f"select count(*) from {t}").fetchone()[0] for t in ("resource", "water", "entity")})
    elif args[0] == "sync":
        db = connect()
        print("tick", sync_live(db))
    elif args[0] == "static":
        print(sync_static(connect()), "rows")
    elif args[0] == "sql":
        for row in connect().execute(" ".join(args[1:])):
            print("\t".join("" if v is None else str(v) for v in row))
    elif args[0] == "patches":
        for p in World().patches():
            if p["tiles"] >= 20:
                print(f"{p['name']:12} {p['tiles']:5} tiles {p['amount']:9,}  box {p['box']}")
    elif args[0] == "map":
        print(World().draw(*map(int, args[1:5])))
    else:
        sys.exit(__doc__)
