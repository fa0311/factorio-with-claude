"""A local copy of the map in SQLite, so layouts can be planned without asking the game.

  bin/world scan                 refresh the base area (our entities' bounding box plus a margin)
  bin/world scan --all           copy every charted chunk into runtime/world.db
  bin/world scan X1 Y1 X2 Y2     refresh only that area
  bin/world sync                 refresh the live tables for the next strip of the base box (machines, stocks)
                                 and add a sample of all flows when the last is 15 s old
  bin/world static               refresh recipes and technologies
  bin/world sql 'select ...'     query the database
  bin/world explain 'select ...' its query plan (which index) and its time
  bin/world patches              resource patches: kind, tiles, amount, bounding box
  bin/world map X1 Y1 X2 Y2      draw an area as text

Map tables (scan): resource(x, y, name, amount) one row per ore tile; water(x, y);
water_chunk(cx, cy, n) water tiles per chunk; entity(name, type, x, y, dir, force, x1, y1, x2,
y2) everything that stands.
Live tables (sync, one STRIP-wide strip of the base box per call, so a row is at most one round
of strips old): machine(id, name, type, x, y, recipe, status, made); stock(x, y, holder, item,
count) for chests, turrets and workers; generator(id, x, y, net, kw); sample(time, tick, key, value) is the history,
keys made:ITEM / used:ITEM (per minute), power:used_kw, power:capacity_kw, research:progress,
evolution. Static tables: recipe, ingredient, product, tech. The director keeps all of it fresh:
`scan()` refreshes the base area every time and the whole charted map at most every 30 minutes;
every RCON call covers at most one 32 x 256 tile block. The base box is kept in meta 'base_box'
and also bounds the live sync.
`World` wraps the queries the layout generators need.

Database rules: every query that is run in a loop or by the director
uses an index (see SCHEMA; `bin/world explain 'select ...'` shows the plan); box queries on
entities go through `overlapping()` (an entity's bounding box reaches at most REACH tiles from
its centre, so the x/y index bounds the search); values are always bound as parameters; writes
are batched with executemany in one transaction; connections are closed (use `with
world.reading() as db:` for a read-only look). The live sync covers one strip of the base box
per call (`sync_live`), the water per chunk is kept in water_chunk (no group-by over every
water tile).
"""
import contextlib
import math
import sqlite3
import sys
import time
from collections import defaultdict

from . import rcon
from .paths import RUNTIME

DB = RUNTIME / "world.db"
ORE_GLYPH = {"iron-ore": "i", "copper-ore": "c", "coal": "k", "stone": "s", "crude-oil": "O", "uranium-ore": "u"}

SCHEMA = """
create table if not exists resource(x int, y int, name text, amount int, primary key (x, y));
create index if not exists resource_name on resource(name, x, y);
create table if not exists water(x int, y int, primary key (x, y));
-- water tiles per chunk (cx = floor(x / 32)), kept by scan_area: no group-by over every tile
create table if not exists water_chunk(cx int, cy int, n int, primary key (cx, cy));
create table if not exists entity(name text, type text, x real, y real, dir int, force text,
                                  x1 real, y1 real, x2 real, y2 real);
create index if not exists entity_xy on entity(x, y);
create index if not exists entity_type on entity(type, force);
create index if not exists entity_force on entity(force, type);
create index if not exists entity_name on entity(name, force);
create table if not exists meta(key text primary key, value text);
-- live state, kept by `sync_live` one strip of the base box at a time
create table if not exists machine(id int primary key, name text, type text, x real, y real, recipe text,
                                   status text, made int);
create index if not exists machine_type on machine(type, status);
create index if not exists machine_x on machine(x);
create table if not exists stock(x real, y real, holder text, item text, count int);
create index if not exists stock_item on stock(item);
create index if not exists stock_x on stock(x);
-- generators by electric network (net) and their most output in kW: the main network's capacity
create table if not exists generator(id int primary key, x real, y real, net int, kw real);
-- history: one row per sync and key (flows per minute, power, research, counts)
create table if not exists sample(time int, tick int, key text, value real);
create index if not exists sample_key on sample(key, time);
create index if not exists sample_time on sample(time);
-- what the game can make; refreshed by `static` (and when a research finishes)
create table if not exists recipe(name text primary key, category text, seconds real, enabled int);
create table if not exists ingredient(recipe text, item text, amount real, fluid int);
create index if not exists ingredient_recipe on ingredient(recipe);
create index if not exists ingredient_item on ingredient(item);
create table if not exists product(recipe text, item text, amount real, fluid int);
create index if not exists product_recipe on product(recipe);
create table if not exists tech(name text primary key, researched int, units int, seconds real,
                                packs text, requires text, trigger text);
"""

REACH = 8   # tiles: no entity's bounding box reaches further from its centre (the widest is 15.6)

# The live sync: one strip of the base box per call (sync_live prepends AREA = the strip,
# BOX = the base box, GEN = {x, y} and NET of a generator of the main network as last seen,
# ALL_GENS = look at every generator of the box, SAMPLE = add the flows, power and research).
# Machines and chests are reported only when their centre is in the strip, so an entity that
# straddles two strips is counted once. The workers' inventories come from the crew's own list.
LIVE = r'''
local s, f = game.surfaces[1], game.forces.player
local names = {}
for k, v in pairs(defines.entity_status) do names[v] = k end
local ax1, ax2, by1, by2 = AREA[1][1], AREA[2][1], BOX[1][2], BOX[2][2]
local function inside(p) return p.x >= ax1 and p.x < ax2 and p.y >= by1 and p.y < by2 end
local out = {}
local function gen_line(g, all)
  out[#out + 1] = string.format("%s %d %.1f %.1f %d %.1f", all and "G" or "g", g.unit_number, g.position.x, g.position.y,
    g.electric_network_id or -1, g.prototype.get_max_power_output() * 60 / 1000)
end
for _, e in pairs(s.find_entities_filtered{area = AREA, force = f, type = {"mining-drill", "furnace", "assembling-machine",
    "lab", "generator", "boiler", "inserter", "rocket-silo", "ammo-turret", "electric-turret", "radar", "offshore-pump"}}) do
  local p = e.position
  if inside(p) then
    local t = e.type
    local crafter = t == "assembling-machine" or t == "furnace"
    local recipe = (crafter or t == "rocket-silo") and e.get_recipe()
    out[#out + 1] = string.format("m %d %s %s %.1f %.1f %s %s %d", e.unit_number, e.name, t, p.x, p.y,
      recipe and recipe.name or "-", names[e.status] or "-", crafter and e.products_finished or 0)
    if t == "generator" and not ALL_GENS then gen_line(e, false) end
  end
end
for _, e in pairs(s.find_entities_filtered{area = AREA, force = f, type = {"container", "ammo-turret"}}) do
  local p = e.position
  if inside(p) then
    local inv = e.get_inventory(e.type == "container" and defines.inventory.chest or defines.inventory.turret_ammo)
    if inv then
      for _, st in pairs(inv.get_contents()) do
        out[#out + 1] = string.format("c %.1f %.1f %s %s %d", p.x, p.y, e.name, st.name, st.count)
      end
    end
  end
end
-- Characters move between strips: every call, all of them in the base box (workers and players).
local seen = {}
local function carried(e)
  if not (e and e.valid) or seen[e.unit_number] then return end
  seen[e.unit_number] = true
  local p = e.position
  if p.x < BOX[1][1] or p.x >= BOX[2][1] or p.y < by1 or p.y >= by2 then return end
  local inv = e.get_inventory(defines.inventory.character_main)
  if inv then
    for _, st in pairs(inv.get_contents()) do
      out[#out + 1] = string.format("k %.1f %.1f %s %s %d", p.x, p.y, e.name, st.name, st.count)
    end
  end
end
local crew = storage.claude and storage.claude.crew
if crew and crew.workers then
  for _, w in pairs(crew.workers) do carried(w.entity) end
end
for _, player in pairs(game.connected_players) do carried(player.character) end
if SAMPLE then
  local minute = defines.flow_precision_index.one_minute
  local items = f.get_item_production_statistics(s)
  for name in pairs(items.input_counts) do
    out[#out + 1] = string.format("s made:%s %.2f", name, items.get_flow_count{name = name, category = "input", precision_index = minute})
  end
  for name in pairs(items.output_counts) do
    out[#out + 1] = string.format("s used:%s %.2f", name, items.get_flow_count{name = name, category = "output", precision_index = minute})
  end
end
-- Power of the main network: the one with the most generator capacity (an arbitrary pole was
-- often on a small island: "0.2 of 39.6 MW" while the plant made 17 MW). The generator of the
-- main network last seen is looked up by position; every generator of the box only when it is
-- gone, its network changed, or ALL_GENS (once per round of strips).
local g = (SAMPLE or ALL_GENS) and GEN and s.find_entities_filtered{position = GEN, radius = 0.5, type = "generator", force = f, limit = 1}[1]
local main = g and g.electric_network_id
if ALL_GENS or ((SAMPLE) and (not main or main ~= NET)) then
  local nets, first = {}, {}
  for _, q in pairs(s.find_entities_filtered{area = BOX, force = f, type = "generator"}) do
    gen_line(q, true)
    local id = q.electric_network_id
    if id then
      nets[id] = (nets[id] or 0) + q.prototype.get_max_power_output()
      first[id] = first[id] or q
    end
  end
  local cap = 0
  main = nil
  for id, c in pairs(nets) do if c > cap then main, cap = id, c end end
  g = main and first[main]
end
if SAMPLE and g then
  local pole
  for _, q in pairs(s.find_entities_filtered{position = g.position, radius = 16, type = "electric-pole", force = f}) do
    if q.electric_network_id == main then pole = q break end
  end
  if pole then
    local stats, used = pole.electric_network_statistics, 0
    for name in pairs(stats.input_counts) do
      used = used + stats.get_flow_count{name = name, category = "input", precision_index = defines.flow_precision_index.five_seconds}
    end
    out[#out + 1] = string.format("s power:used_kw %.1f", used * 60 / 1000)
  end
end
if g then out[#out + 1] = string.format("n %d %.1f %.1f", main, g.position.x, g.position.y) end
if SAMPLE then
  out[#out + 1] = string.format("s research:progress %.4f", f.current_research and f.research_progress or 0)
  out[#out + 1] = "s evolution " .. game.forces.enemy.get_evolution_factor(s)
end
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
    """A connection that may write. WAL: readers never block the writer and the writer never
    blocks them; timeout=30 is SQLite's busy_timeout for the rare writer-writer wait."""
    db = sqlite3.connect(DB, timeout=30)
    db.execute("pragma journal_mode = wal")
    db.execute("pragma synchronous = normal")          # safe with WAL; no fsync per commit
    db.execute("pragma journal_size_limit = 33554432")  # the WAL file shrinks back to 32 MB after a checkpoint
    fresh = not db.execute("select 1 from sqlite_master where name = 'water_chunk'").fetchone()
    db.executescript(SCHEMA)
    if fresh or not db.execute("select 1 from sqlite_master where name = 'sqlite_stat1'").fetchone():
        with db:
            if fresh:
                rebuild_water_chunks(db)
            db.execute("analyze")   # the planner's statistics (0.15 s), so it picks the right index
    return db


@contextlib.contextmanager
def reading(timeout=10):
    """`with world.reading() as db:` a read-only connection that is always closed."""
    db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=timeout)
    try:
        yield db
    finally:
        db.close()


def overlapping(db, box, columns="name, type, x, y, x1, y1, x2, y2, force", where="", params=()):
    """Entities whose bounding box overlaps box = (x1, y1, x2, y2), through the x/y index: the
    centre of such an entity lies within REACH of the box. `where` adds conditions (bound by
    `params`), e.g. where="force = ?", params=("player",)."""
    x1, y1, x2, y2 = box
    sql = (f"select {columns} from entity where x between ? and ? and y between ? and ? "
           "and x2 > ? and x1 < ? and y2 > ? and y1 < ?" + (f" and ({where})" if where else ""))
    return db.execute(sql, (x1 - REACH, x2 + REACH, y1 - REACH, y2 + REACH, x1, x2, y1, y2, *params)).fetchall()


def water_chunks(db):
    """{(cx, cy): water tiles} of every scanned chunk with water (cx = floor(x / 32))."""
    return {(cx, cy): n for cx, cy, n in db.execute("select cx, cy, n from water_chunk where n > 0")}


def rebuild_water_chunks(db, box=None):
    """Recount water_chunk for the chunks that overlap box (x1, y1, x2, y2), or all of them."""
    if box is None:
        db.execute("delete from water_chunk")
        db.execute("insert into water_chunk select (x + 1048576) / 32 - 32768, (y + 1048576) / 32 - 32768, count(*) "
                   "from water group by 1, 2")
        return
    x1, y1, x2, y2 = box
    rows = []
    for cx in range(math.floor(x1 / 32), math.floor((x2 - 1) / 32) + 1):
        for cy in range(math.floor(y1 / 32), math.floor((y2 - 1) / 32) + 1):
            n = db.execute("select count(*) from water where x >= ? and x < ? and y >= ? and y < ?",
                           (cx * 32, cx * 32 + 32, cy * 32, cy * 32 + 32)).fetchone()[0]
            rows.append((cx, cy, n))
    db.executemany("insert or replace into water_chunk values (?, ?, ?)", rows)


STRIP = 256          # tiles: the width of the part of the base box one live sync looks at
SAMPLE_EVERY = 15    # seconds between two samples of the flows, power and research
SAMPLE_KEEP = 48 * 3600


def strips(box):
    x1, y1, x2, y2 = box
    return [(x, min(x + STRIP, x2)) for x in range(x1, x2, STRIP)] or [(x1, x2)]


def sync_live(db, now=None):
    """One strip of the base box (STRIP tiles wide, in turn from west to east): replace its
    machines, chest and turret contents and generators; the workers' inventories every call; one
    sample of every flow, the power and the research when the last is SAMPLE_EVERY old. A full
    round of strips refreshes everything (the whole box in one call took 40-60 ms of game time,
    every client's frame, 2026-12-19; a strip takes a fifth of it). Returns the tick."""
    now = int(now or time.time())
    box = base_box(db) or FALLBACK_BOX
    x1, y1, x2, y2 = box
    parts = strips(box)
    i = int(meta(db, "live_strip") or 0) % len(parts)
    sx1, sx2 = parts[i]
    sample = now - int(meta(db, "sampled") or 0) >= SAMPLE_EVERY
    gen = (meta(db, "power_gen") or "").split()
    all_gens = i == 0 or len(gen) != 3
    head = (f"local AREA = {{{{{sx1}, {y1}}}, {{{sx2}, {y2}}}}}\n"
            f"local BOX = {{{{{x1}, {y1}}}, {{{x2}, {y2}}}}}\n"
            + (f"local GEN, NET = {{{float(gen[1])}, {float(gen[2])}}}, {int(gen[0])}\n" if len(gen) == 3 else "local GEN, NET = nil, nil\n")
            + f"local SAMPLE, ALL_GENS = {'true' if sample else 'false'}, {'true' if all_gens else 'false'}\n")
    rows = [line.split(" ") for line in rcon.lua(head + LIVE, timeout=30).split("\n") if line]
    tick = next(int(r[1]) for r in rows if r[0] == "t")
    machines, stock, gens, gens_all, samples, main = [], [], [], [], [], None
    for r in rows:
        kind = r[0]
        if kind == "m":
            machines.append((int(r[1]), r[2], r[3], float(r[4]), float(r[5]), None if r[6] == "-" else r[6], r[7], int(r[8])))
        elif kind in ("c", "k"):
            stock.append((float(r[1]), float(r[2]), r[3], r[4], int(r[5])))
        elif kind in ("g", "G"):
            (gens_all if kind == "G" else gens).append((int(r[1]), float(r[2]), float(r[3]), int(r[4]), float(r[5])))
        elif kind == "s":
            samples.append((now, tick, r[1], float(r[2])))
        elif kind == "n":
            main = (int(r[1]), r[2], r[3])
    research = next((r[1] for r in rows if r[0] == "r"), None)
    with db:
        db.execute("delete from machine where x >= ? and x < ?", (sx1, sx2))
        db.execute("delete from stock where x >= ? and x < ? and holder != 'character'", (sx1, sx2))
        db.execute("delete from stock where holder = 'character'")
        if i == 0:   # the box moved or shrank: what lies outside it is not seen any more
            for table in ("machine", "stock"):
                db.execute(f"delete from {table} where x < ? or x >= ? or y < ? or y >= ?", (x1, x2, y1, y2))
        if all_gens or gens_all:   # every generator of the box was looked at
            db.execute("delete from generator")
            db.executemany("insert or replace into generator values (?, ?, ?, ?, ?)", gens_all)
        else:
            db.execute("delete from generator where x >= ? and x < ?", (sx1, sx2))
            db.executemany("insert or replace into generator values (?, ?, ?, ?, ?)", gens)
        db.executemany("insert or replace into machine values (?, ?, ?, ?, ?, ?, ?, ?)", machines)
        db.executemany("insert into stock values (?, ?, ?, ?, ?)", stock)
        if main:
            db.execute("insert or replace into meta values ('power_gen', ?)", (" ".join(map(str, main)),))
        if sample:
            if main:
                cap = db.execute("select coalesce(sum(kw), 0) from generator where net = ?", (main[0],)).fetchone()[0]
                samples.append((now, tick, "power:capacity_kw", round(cap, 1)))
            db.executemany("insert into sample values (?, ?, ?, ?)", samples)
            db.execute("insert or replace into meta values ('sampled', ?)", (str(now),))
            db.execute("delete from sample where time < ?", (now - SAMPLE_KEEP,))
        if research:
            db.execute("insert or replace into meta values ('research', ?)", (research,))
        db.executemany("insert or replace into meta values (?, ?)",
                       [("tick", str(tick)), ("synced", str(now)), ("live_strip", str((i + 1) % len(parts)))])
    return tick


def sync_static(db):
    """Recipes and technologies as the game has them now."""
    rows = [line.split(" ") for line in rcon.lua(STATIC, timeout=60).split("\n") if line]
    recipes, ingredients, products, techs = [], [], [], []
    for r in rows:
        if r[0] == "R":
            recipes.append((r[1], r[2], float(r[3]), int(r[4])))
        elif r[0] in ("I", "P"):
            (ingredients if r[0] == "I" else products).append((r[1], r[2], float(r[3]), int(r[4])))
        elif r[0] == "T":
            techs.append((r[1], int(r[2]), int(r[3]), float(r[4]), r[5], r[6], r[7]))
    with db:
        for table in ("recipe", "ingredient", "product", "tech"):   # constant names, never input
            db.execute(f"delete from {table}")
        db.executemany("insert into recipe values (?, ?, ?, ?)", recipes)
        db.executemany("insert into ingredient values (?, ?, ?, ?)", ingredients)
        db.executemany("insert into product values (?, ?, ?, ?)", products)
        db.executemany("insert into tech values (?, ?, ?, ?, ?, ?, ?)", techs)
    return len(rows)


def scan_area(db, x1, y1, x2, y2):
    """Replace what the database knows about [x1,x2) x [y1,y2), in one transaction."""
    lines = rcon.lua(SCAN % (x1, y1, x2, y2), timeout=60).split("\n")
    ore, water, ents = [], [], []
    for line in lines:
        p = line.split(" ")
        if p[0] == "r":
            ore.append((int(p[2]), int(p[3]), p[1], int(p[4])))
        elif p[0] == "w":
            water.append((int(p[1]), int(p[2])))
        elif p[0] == "e":
            ents.append((p[1], p[2], float(p[3]), float(p[4]), int(p[5]), p[6], *map(float, p[7:11])))
    box = (x1, x2, y1, y2)
    with db:
        db.execute("delete from resource where x >= ? and x < ? and y >= ? and y < ?", box)
        db.execute("delete from water where x >= ? and x < ? and y >= ? and y < ?", box)
        db.execute("delete from entity where x >= ? and x < ? and y >= ? and y < ?", box)
        db.executemany("insert or replace into resource values (?, ?, ?, ?)", ore)
        db.executemany("insert or replace into water values (?, ?)", water)
        db.executemany("insert into entity values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", ents)
        rebuild_water_chunks(db, (x1, y1, x2, y2))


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
    elif args[0] == "explain":   # the query plan and the time of one query (read-only)
        with reading() as db:
            query = " ".join(args[1:])
            for row in db.execute("explain query plan " + query):
                print("plan:", row[3])
            began = time.perf_counter()
            n = len(db.execute(query).fetchall())
            print(f"{n} rows in {(time.perf_counter() - began) * 1000:.1f} ms")
    elif args[0] == "patches":
        for p in World().patches():
            if p["tiles"] >= 20:
                print(f"{p['name']:12} {p['tiles']:5} tiles {p['amount']:9,}  box {p['box']}")
    elif args[0] == "map":
        print(World().draw(*map(int, args[1:5])))
    else:
        sys.exit(__doc__)
