"""The rocket block: everything from ore and crude oil to a launched rocket, generated from code.

  bin/rocket                  list the plans
  bin/rocket all [-q]         generate every plans/rocket-*.json in order (stage 1, then stage 2)
  bin/rocket stage1 [-q]      only stage 1 (the first launch)
  bin/rocket stage2 [-q]      only stage 2 (satellites; needs the stage 1 files)
  bin/rocket numbers          the rates, machine counts, raw bill and power behind the design
  bin/rocket belts PLAN...    belt and inserter check of plan files (dead ends, unfed belts, inserters in the air)
  bin/rocket check            bin/oil's checker on every rocket plan + the belt check

The block stands on the open ground between the east oil field and the east copper patch
(x 100..250, y -20..75, see docs/rocket.md). It takes copper ore from its own mine on the east
patch; iron ore, coal, crude oil, water and electricity come in at fixed inlets. Inside it
smelts with electric furnaces (no fuel belts) and makes cable, circuits, processing units, low
density structure, plastic, sulfuric acid, solid and rocket fuel itself. Stage 1 ends in three
buffer chest lines at the silo, so the parts pile up while rocket-silo is still being researched.

All rates are read from the game (runtime/prototypes.json via agent/oil.py, runtime/world.db).
The pipe router and the fluid/power checker are agent/oil.py's; nothing there is changed.
"""
import json
import math
import sys
from collections import Counter, defaultdict

from . import layout, oil
from .layout import OPPOSITE, PLANS, STEP
from .oil import FluidPlan, PROTOS, check, footprint, register_sizes

ITEMS = oil.OIL_ITEMS + ["assembling-machine-2", "electric-furnace", "rocket-silo", "cargo-landing-pad",
                         "fast-inserter", "iron-chest", "steel-chest", "medium-electric-pole", "radar"]
ASM, CHEM, FURNACE, POLE = "assembling-machine-2", "chemical-plant", "electric-furnace", "medium-electric-pole"
INS, FAST, LONG = "inserter", "fast-inserter", "long-handed-inserter"

# --- where everything stands (tiles; y grows south) ------------------------------------------

MINE_X = (224, 249)            # the east copper patch (225..247, -7..20)
BANDS = [-2, 5, 12, 19]        # belt rows of the four mine bands = ore rows of the copper furnace rows
CU_X, CU_N = 194, 10           # copper furnaces: 10 per row, x 194..223; plates leave west at x = 193
FE_X, FE_N = 126, 12           # iron furnaces: 2 rows of 12, x 126..161
FE_Y = (-14, -7)               # ore rows of the two iron rows (plates on y = -8 and -1, flowing east)
ST_X, ST_N = 166, 8            # steel furnaces x 166..189, fed by the plates of iron row A on y = -8
ORE_IN = (108, -16)            # INLET: iron ore arrives here on a belt heading east (15/s)
EC_X = 148                     # circuit rows x 148..191 (4 units of cable-circuit-cable)
EC_Y = (3, 11)                 # top (iron belt) of the two circuit rows
MID_Y = 20                     # the LDS / advanced circuit strip: steel 20, copper 21, ..., out 28
LDS_X, LDS_N = 133, 8
AC_X, AC_UNITS = 159, 3
PU_X, PU_N, PU_Y = 174, 6, 31  # processing units: acid header 31, machines 32..34, belts 36 / 37
RF_X, RF_N, RF_Y = 160, 8, 40  # rocket fuel: light oil header 40, machines 41..43, belts 45 / 46
CH_Y = 50                      # chemical plants (facing south) rows 50..52; belts 48 (near) / 47 (far)
PLASTIC = [134, 138]
SULFUR, ACID, CRACK = 142, 146, 154
SOLID = [162, 166, 170, 174, 178]
REF_Y = 61                     # refineries rows 61..65, facing north
REFS = [162, 168, 174, 180]
LIGHT_ROW, HEAVY_ROW, GAS_ROW, CRUDE_ROW, WATER_ROW = REF_Y - 6, REF_Y - 4, REF_Y - 2, REF_Y + 6, REF_Y + 8
COAL_IN = (110, 47)            # INLET: coal arrives here on a belt heading east (2/s)
SILO = (114, 33)               # top-left of the silo (9x9)
KIT = (198, 32)                # top-left machine of the silo kit (the one-off ingredients)
SPINE = 132                    # head of the plastic|circuit belt, the plastic column


def glyphs():
    return {"transport-belt": {"north": "^", "south": "v", "east": ">", "west": "<"},
            "underground-belt": "u", "splitter": "S", "electric-mining-drill": "D", INS: "i", FAST: "f",
            LONG: "l", "small-electric-pole": "+", POLE: "+", "pumpjack": "J", "oil-refinery": "R",
            CHEM: "C", "offshore-pump": "P", "storage-tank": "T", "pump": "p", "iron-chest": "c",
            "steel-chest": "c", ASM: "A", FURNACE: "F", "rocket-silo": "X", "cargo-landing-pad": "L",
            "radar": "r"}


class Block(FluidPlan):
    """A FluidPlan with the pieces the rocket block is made of."""

    def __init__(self, name, description="", **kw):
        register_sizes(ITEMS)
        super().__init__(name, description, **kw)

    # -- small pieces --

    def ins(self, x, y, drop, kind=INS):
        return self.add(kind, x, y, drop=drop)

    def pole(self, x, y):
        return self.add(POLE, x, y)

    def asm(self, x, y, recipe, dir="north", item=ASM):
        return self.machine(item, x, y, dir=dir, recipe=recipe)

    def chest_in(self, x, y, side, put=None, kind=INS):
        """A chest feeding the machine tile-neighbour: the inserter at x,y drops away from
        `side`, the chest stands one tile further out on `side`."""
        dx, dy = STEP[side]
        self.ins(x, y, OPPOSITE[side], kind)
        self.add("iron-chest", x + dx, y + dy, **({"put": put} if put else {}))

    def pipe_to(self, start, fluid, goals=None, **kw):
        """Route a pipe from (tile, into) to this plan's `fluid` network (or to `goals`)."""
        tile, into = start
        goals = goals if goals is not None else self.network_goals(fluid, near=tile, limit=kw.pop("limit", 80))
        kw.setdefault("margin", 20)
        return self.connect((tile, into), goals, fluid, **kw)

    def port_of(self, n, fluid):
        (tile, into, _), = self.ports(n, fluid)
        return tile, into

    # -- rows --

    def furnace_line(self, x, ore_y, n, up=False):
        """n electric furnaces side by side: ore belt on ore_y, inserters, furnaces (3 rows),
        inserters, plate belt on ore_y + 6 (with `up`: on ore_y - 6, the row stands north of
        its ore belt). The belts are laid by the caller."""
        s = -1 if up else 1
        for i in range(n):
            fx = x + 3 * i
            self.add(FURNACE, fx, ore_y + (-4 if up else 2))
            self.ins(fx + 1, ore_y + s, "north" if up else "south")
            self.ins(fx + 1, ore_y + 5 * s, "north" if up else "south")
            if i % 2 == 0:
                self.pole(fx + 2, ore_y + s)
                self.pole(fx + 2, ore_y + 5 * s)

    def circuit_row(self, x, y, units):
        """`units` of cable - circuit - cable with the cable handed over by fast inserters:
        y iron belt (long-handed), y+1 copper belt, y+2 inserters, y+3..5 machines, y+6
        inserters, y+7 circuit belt. 11 tiles per unit, about 1.2 circuits/s each."""
        for u in range(units):
            ux = x + 11 * u
            self.asm(ux, y + 3, "copper-cable")
            self.asm(ux + 4, y + 3, "electronic-circuit")
            self.asm(ux + 8, y + 3, "copper-cable")
            self.ins(ux + 3, y + 4, "east", FAST)
            self.ins(ux + 7, y + 4, "west", FAST)
            self.ins(ux + 1, y + 2, "south", FAST)
            self.ins(ux + 9, y + 2, "south", FAST)
            self.ins(ux + 5, y + 2, "south", LONG)
            self.ins(ux + 5, y + 6, "south", FAST)
            self.pole(ux + 3, y + 3)
            self.pole(ux + 7, y + 3)

    def fluid_row(self, x, y, n, recipe, fluid, near=FAST):
        """n assemblers taking one fluid from a pipe header along their north side:
        y header, y+1..3 machines, y+4 inserters (near belt in, long-handed out), y+5 input
        belt, y+6 product belt. Returns the header's west end."""
        for i in range(n):
            mx = x + 3 * i
            self.asm(mx, y + 1, recipe)
            self.ins(mx, y + 4, "north", near)
            self.ins(mx + 1, y + 4, "south", LONG)
            if i % 2 == 0 or i == n - 1:
                self.pole(mx + 2, y + 4)
        self.line((x, y), (x + 3 * n - 1, y), fluid)
        return (x, y)

    def draw(self, margin=2, box=None):
        letter = {"water": "w", "crude-oil": "o", "petroleum-gas": "g", "heavy-oil": "h",
                  "light-oil": "l", "lubricant": "b", "sulfuric-acid": "a"}
        glyph = glyphs()
        marks = {}
        for cell, i in self.tiles.items():
            e = self.entities[i]
            if e["item"] == "pipe":
                marks[cell] = letter.get(e.get("fluid"), "=")
            elif e["item"] == "pipe-to-ground":
                marks[cell] = "|" if e["dir"] in ("north", "south") else "-"
            else:
                g = glyph.get(e["item"], "?")
                marks[cell] = g[e.get("dir", "north")] if isinstance(g, dict) else g
        xs, ys = [c[0] for c in marks], [c[1] for c in marks]
        for cell in self.reserved:
            marks.setdefault(cell, "%")
        x1, y1, x2, y2 = box or (min(xs) - margin, min(ys) - margin, max(xs) + margin + 1, max(ys) + margin + 1)
        return self.world.draw(x1, y1, x2, y2, marks)


# --- stage 1 ----------------------------------------------------------------------------------

def smelting(p):
    """Copper mine and furnaces, iron and steel furnaces. Returns the number of copper drills."""
    drills = 0
    for by in BANDS:
        p.phase = 10
        n, end = p.mine_band("copper-ore", by, *MINE_X, flow="west")
        drills += n
        p.furnace_line(CU_X, by, CU_N)
        if end:
            p.belt([(end[0] - 1, by), (CU_X, by)])                    # ore straight into the furnace row
        p.belt([(CU_X + 3 * CU_N - 1, by + 6), (CU_X - 1, by + 6)])  # plates leave west
    # Iron: ore comes along y = -16 from the west, runs west along row A, turns, east along row B.
    p.phase = 11
    a, b = FE_Y
    east = FE_X + 3 * FE_N                                           # 162: the column east of the rows
    for y in FE_Y:
        p.furnace_line(FE_X, y, FE_N)
    p.belt([ORE_IN, (east, ORE_IN[1]), (east, a), (FE_X - 1, a), (FE_X - 1, b), (east - 1, b)])
    p.belt([(FE_X, a + 6), (ST_X + 3 * ST_N, a + 6)])                # plates A: east, through the steel row
    p.belt([(FE_X, b + 6), (east, b + 6)])                           # plates B: east
    p.furnace_line(ST_X, a + 6, ST_N, up=True)                       # steel: 5 plates -> 1, 8 s each
    p.belt([(ST_X + 3 * ST_N - 1, a), (ST_X - 1, a)])                # steel leaves west on y = -14
    return drills


def rows(p):
    """Circuits, advanced circuits, low density structure, processing units, rocket fuel."""
    p.phase = 20
    for y in EC_Y:
        p.circuit_row(EC_X, y, 4)
    # Advanced circuits: a cable machine between two circuit machines.
    t = MID_Y
    for u in range(AC_UNITS):
        ux = AC_X + 11 * u
        p.asm(ux, t + 3, "advanced-circuit")
        p.asm(ux + 4, t + 3, "copper-cable")
        p.asm(ux + 8, t + 3, "advanced-circuit")
        p.ins(ux + 3, t + 4, "west")
        p.ins(ux + 7, t + 4, "east")
        p.ins(ux + 5, t + 2, "south")
        for ax in (ux, ux + 8):
            p.ins(ax, t + 6, "north")
            p.ins(ax + 1, t + 6, "south", LONG)
        p.pole(ux + 3, t + 3)
        p.pole(ux + 7, t + 3)
    # Low density structure: copper near (fast), steel far, plastic near south.
    for i in range(LDS_N):
        mx = LDS_X + 3 * i
        p.asm(mx, t + 3, "low-density-structure")
        p.ins(mx, t + 2, "south", FAST)
        p.ins(mx + 1, t + 2, "south", LONG)
        p.ins(mx, t + 6, "north")
        p.ins(mx + 1, t + 6, "south", LONG)
        if i % 2 == 0:
            p.pole(mx + 2, t + 2)
            p.pole(mx + 2, t + 6)
    p.fluid_row(PU_X, PU_Y, PU_N, "processing-unit", "sulfuric-acid")
    p.fluid_row(RF_X, RF_Y, RF_N, "rocket-fuel", "light-oil", near=INS)


def chemistry(p):
    """Refineries, cracking, solid fuel, plastic, sulfur and acid, headers and tanks."""
    p.phase = 30
    y = CH_Y
    plants = {}
    for x in PLASTIC:
        plants[x] = p.asm(x, y, "plastic-bar", "south", CHEM)
        p.ins(x + 1, y - 1, "north", FAST)       # plastic onto the near belt
        p.ins(x, y - 1, "south", LONG)           # coal from the far belt
    plants[SULFUR] = p.asm(SULFUR, y, "sulfur", "south", CHEM)
    plants[ACID] = p.asm(ACID, y, "sulfuric-acid", "south", CHEM)
    p.ins(SULFUR + 3, y + 1, "east")             # sulfur straight into the acid plant
    p.chest_in(ACID, y - 1, "north", put={"iron-plate": 400})   # 1 plate per 50 acid: 400 last 20,000 acid
    plants[CRACK] = p.asm(CRACK, y, "heavy-oil-cracking", "south", CHEM)
    for x in SOLID:
        plants[x] = p.asm(x, y, "solid-fuel-from-light-oil", "south", CHEM)
        p.ins(x + 1, y - 1, "north", FAST)
    for x in PLASTIC + [SULFUR, ACID + 4, CRACK + 4] + SOLID:
        p.pole(x + 3, y - 1)
    refs = [p.asm(x, REF_Y, "advanced-oil-processing", "north", "oil-refinery") for x in REFS]
    for x in REFS:
        p.pole(x + 5, REF_Y + 2)
    p.pole(REFS[0] - 1, REF_Y + 2)
    # Headers.
    p.phase = 31
    p.line((CRACK + 3, LIGHT_ROW), (REFS[-1] + 4, LIGHT_ROW), "light-oil")
    p.line((CRACK, HEAVY_ROW), (REFS[-1] + 2, HEAVY_ROW), "heavy-oil")
    p.line((PLASTIC[0] + 2, GAS_ROW), (REFS[-1] + 4, GAS_ROW), "petroleum-gas")
    p.line((REFS[0] + 3, CRUDE_ROW), (REFS[-1] + 3, CRUDE_ROW), "crude-oil")
    p.line((CRACK + 2, WATER_ROW), (REFS[-1] + 1, WATER_ROW), "water")
    for n in refs:
        t, _ = p.port_of(n, "petroleum-gas")
        p.lay_pipe(t, "petroleum-gas")
        t, _ = p.port_of(n, "heavy-oil")
        oil._dive(p, t[0], t[1], HEAVY_ROW + 1, "heavy-oil")
        t, _ = p.port_of(n, "light-oil")
        oil._dive(p, t[0], t[1], LIGHT_ROW + 1, "light-oil")
        t, _ = p.port_of(n, "crude-oil")
        p.lay_pipe(t, "crude-oil")
        p.pipe_to(p.port_of(n, "water"), "water", margin=6)
    # Chemical plants to the headers.
    for x in SOLID:
        p.pipe_to(p.port_of(plants[x], "light-oil"), "light-oil", margin=6)
    for x in PLASTIC + [SULFUR]:
        p.pipe_to(p.port_of(plants[x], "petroleum-gas"), "petroleum-gas", margin=8)
    p.pipe_to(p.port_of(plants[CRACK], "heavy-oil"), "heavy-oil", margin=8)
    p.pipe_to(p.port_of(plants[CRACK], "light-oil"), "light-oil", margin=8)
    for x in (CRACK, ACID, SULFUR):
        p.pipe_to(p.port_of(plants[x], "water"), "water", margin=14)
    # Tanks: the buffers that absorb the small mismatch between gas and light oil.
    for (tx, ty), fluid in (((187, 52), "light-oil"), ((187, 57), "petroleum-gas")):
        n = p.machine("storage-tank", tx, ty, fluid=fluid)
        p.pipe_to(((tx - 1, ty), "east"), fluid, margin=8)
    # Acid to the processing units, light oil to the rocket fuel row.
    p.phase = 32
    p.pipe_to(p.port_of(plants[ACID], "sulfuric-acid"), "sulfuric-acid", margin=25)
    p.pipe_to(((RF_X - 1, RF_Y), "east"), "light-oil", margin=25,
              goals=p.network_goals("light-oil", box=(CRACK, CH_Y, 10 ** 6, 10 ** 6)))
    return plants


def kit(p):
    """The silo's own ingredients, made once: gears and pipes into engines, engines and
    lubricant into electric engines, concrete, and the silo itself. Chests are filled by hand
    (see docs/rocket.md for the amounts); lubricant comes from its own plant on the heavy oil."""
    p.phase = 60
    x, a = KIT
    p.asm(x, a, "iron-gear-wheel")
    p.asm(x + 4, a, "engine-unit")
    p.asm(x + 8, a, "pipe")
    ee = p.asm(x + 4, a + 4, "electric-engine-unit", "south")
    p.asm(x + 8, a + 4, "rocket-silo")
    con = p.asm(x + 12, a + 4, "concrete")
    lube = p.asm(x + 3, a + 8, "lubricant", "south", CHEM)
    p.ins(x + 3, a + 1, "east")                  # gears -> engines
    p.ins(x + 7, a + 1, "west")                  # pipes -> engines
    p.ins(x + 9, a + 3, "south")                 # pipes -> silo
    p.ins(x + 5, a + 3, "south")                 # engines -> electric engines
    p.ins(x + 7, a + 5, "east")                  # electric engines -> silo
    p.ins(x + 11, a + 5, "west")                 # concrete -> silo
    p.chest_in(x + 1, a - 1, "north")            # iron plate for gears (400)
    p.chest_in(x + 5, a - 1, "north")            # steel for engines (200)
    p.chest_in(x + 9, a - 1, "north")            # iron plate for pipes (500)
    p.chest_in(x + 3, a + 5, "west")             # circuits for electric engines (400)
    p.chest_in(x + 8, a + 7, "south")            # steel for the silo (1000)
    p.chest_in(x + 10, a + 7, "south")           # processing units for the silo (200)
    p.ins(x + 9, a + 7, "south")                 # the silo comes out here
    p.add("iron-chest", x + 9, a + 8)
    p.chest_in(x + 15, a + 4, "east")            # stone brick for concrete (500)
    p.chest_in(x + 15, a + 6, "east")            # iron ore for concrete (100)
    for t in ((x + 3, a + 3), (x + 11, a + 3), (x + 3, a - 1), (x + 7, a - 1), (x + 7, a + 7), (x + 15, a + 5)):
        p.pole(*t)
    p.phase = 61
    p.lay_pipe((x + 5, a + 7), "lubricant")      # the plant's outlet is the electric engines' inlet
    p.pipe_to(p.port_of(lube, "heavy-oil"), "heavy-oil", margin=30, limit=200)
    p.pipe_to(p.port_of(con, "water"), "water", margin=40, limit=200)


def belts(p):
    """Every belt between the rows. Fixed runs first, then the routed ones (they dive under)."""
    p.phase = 40
    t = MID_Y
    e1, e2 = EC_Y
    hx = CU_X - 2                                             # 192: the column between rows and furnaces
    # Copper rows 1 and 2 into the circuit rows.
    p.belt([(hx, BANDS[0] + 6), (EC_X, e1 + 1)])
    p.belt([(hx, BANDS[1] + 6), (hx, e2 + 1), (EC_X, e2 + 1)])
    # Copper rows 3 and 4 meet head-on above and below the head of the LDS / AC copper belt:
    # one lane each.
    p.belt([(hx, BANDS[2] + 6), (hx, t)], last="south")
    p.belt([(hx, BANDS[3] + 6), (hx, t + 2)], last="north")
    p.belt([(hx, t + 1), (LDS_X, t + 1)])
    # Iron: plates B from the west and what the steel row leaves of plates A from the east meet
    # head-on, run down the east side, west along circuit row 1, turn, east along row 2.
    a6, b6 = FE_Y[0] + 6, FE_Y[1] + 6
    p.belt([(ST_X + 3 * ST_N + 1, a6), (hx + 1, a6), (hx + 1, b6)], last="west")
    p.belt([(FE_X + 3 * FE_N + 1, b6), (hx - 1, b6)], last="east")
    p.belt([(hx, b6), (hx, e1), (EC_X - 1, e1), (EC_X - 1, e2), (EC_X + 40, e2)])
    # Circuits out: row 1 dives under the iron column, both meet head-on and run south.
    mx = SPINE - 1                                            # 131
    p.belt([(EC_X + 40, e1 + 7), (EC_X + 1, e1 + 7)])
    p.add("underground-belt", EC_X, e1 + 7, dir="west", ug="input")
    p.add("underground-belt", EC_X - 2, e1 + 7, dir="west", ug="output")
    p.belt([(EC_X - 3, e1 + 7), (mx - 2, e1 + 7), (mx - 2, e2 + 7), (mx, e2 + 7)], last="south")
    p.belt([(EC_X + 40, e2 + 7), (mx + 1, e2 + 7)])
    p.belt([(mx, e2 + 8), (mx, t + 4)])
    # A splitter: one half to the head of the plastic|circuit belt, the other to the processing units.
    p.add("splitter", mx - 1, t + 5, dir="south")
    p.belt([(mx, t + 6), (SPINE, t + 6)], last="south")
    # Plastic: west along the plants, north up the spine into the head from the south.
    p.belt([(PLASTIC[-1] + 1, CH_Y - 2), (SPINE, CH_Y - 2), (SPINE, t + 8)])
    p.belt([(SPINE, t + 7), (AC_X + 32, t + 7)])              # the plastic|circuit belt (LDS, then AC)
    # Product belts of the middle strip.
    p.belt([(LDS_X + 3 * LDS_N - 2, t + 8), (LDS_X + 1, t + 8)])
    p.add("underground-belt", LDS_X, t + 8, dir="west", ug="input")       # under the spine
    p.add("underground-belt", SPINE - 4, t + 8, dir="west", ug="output")
    sx = SILO[0] + 12                                         # 126: the column the three product belts end in
    p.belt([(SPINE - 5, t + 8), (sx, t + 8), (sx, SILO[1] + 2)])
    p.belt([(AC_X + 1, t + 8), (hx, t + 8), (hx + 1, t + 8), (hx + 1, PU_Y + 6), (hx, PU_Y + 6)], last="north")
    # Processing units: circuits from the north, advanced circuits from the south, head-on.
    p.belt([(hx, PU_Y + 5), (PU_X, PU_Y + 5)])
    p.belt([(PU_X + 3 * PU_N - 2, PU_Y + 6), (PU_X - 1, PU_Y + 6)])
    # Rocket fuel: solid fuel east along the plants, up, west along the row.
    p.belt([(SOLID[0] + 1, CH_Y - 2), (RF_X + 3 * RF_N, CH_Y - 2), (RF_X + 3 * RF_N, RF_Y + 5), (RF_X, RF_Y + 5)])
    p.belt([(RF_X + 3 * RF_N - 2, RF_Y + 6), (RF_X - 1, RF_Y + 6)])
    # Coal along the far belt of the plastic plants.
    # Routed: they cross the spine.
    p.phase = 41
    p.route((mx - 1, t + 6), (hx, PU_Y + 4), last="south")              # circuits to the processing units
    p.route((PU_X - 2, PU_Y + 6), (sx, SILO[1] + 4), last="west")        # processing units to the silo
    p.route((RF_X - 2, RF_Y + 6), (sx, SILO[1] + 6), last="north")       # rocket fuel
    p.route(COAL_IN, (PLASTIC[-1], CH_Y - 3), straight=True)            # coal along the plastic plants' far belt
    # Steel: north of the iron rows to the west side, down, into the LDS row.
    y = FE_Y[0]
    p.add("transport-belt", ST_X - 2, y, dir="north")
    p.add("transport-belt", ST_X - 2, y - 1, dir="west")
    p.add("underground-belt", ST_X - 3, y - 1, dir="west", ug="input")
    p.add("underground-belt", FE_X + 3 * FE_N - 1, y - 1, dir="west", ug="output")
    p.belt([(FE_X + 3 * FE_N - 2, y - 1), (FE_X - 2, y - 1), (FE_X - 2, t - 1)])
    p.route((FE_X - 2, t), (LDS_X + 3 * LDS_N - 2, t))


def silo(p):
    """The silo and the buffer chests in front of it: belt -> inserter -> chest -> inserter ->
    silo. The chests fill while rocket-silo is researched; the silo goes in last."""
    p.phase = 50
    x, y = SILO
    for row in (1, 2, 4, 6, 7):                                # LDS x2 chests, PU, RF x2
        p.ins(x + 11, y + row, "west", FAST)
        p.add("iron-chest", x + 10, y + row)
        p.ins(x + 9, y + row, "west", FAST)
    p.pole(x + 11, y + 3)
    p.pole(x + 9, y + 5)
    p.phase = 51
    p.add("rocket-silo", x, y, recipe="rocket-part")


STAGE1 = ["rocket-rows"]


def stage1():
    """Stage 1: the whole block for the first launch."""
    p = Block("rocket-rows", "Rocket block", replaces=[])
    drills = smelting(p)
    rows(p)
    plants = chemistry(p)
    belts(p)
    silo(p)
    kit(p)
    return p, drills


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    p, drills = stage1()
    print(p.draw())
    print("drills", drills, "problems", p.problems)
    print(p.bill())
