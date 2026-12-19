"""The rocket block: everything from ore and crude oil to a launched rocket, generated from code.

  bin/rocket                  list the plans
  bin/rocket all [-q]         generate every plans/rocket-*.json in order (stage 1, then stage 2)
  bin/rocket stage1 [-q]      only stage 1 (the first launch)
  bin/rocket stage2 [-q]      only stage 2 (satellites; needs the stage 1 files)
  bin/rocket numbers          the rates, machine counts, raw bill and power behind the design
  bin/rocket belts PLAN...    belt and inserter check of plan files (dead ends, unfed belts, inserters in the air)
  bin/rocket check            bin/oil's checker on every rocket plan + the belt check

The endgame (docs/rocket.md, "打ち上げまでの手順"); each command reads the game first and refuses
what cannot work; --dry shows what it would do:
  bin/rocket status           stage, silo state, rocket parts, kit stock, what is missing
  bin/rocket kit              send a runner with what the silo kit's chests still need
  bin/rocket silo             take the finished silo from the kit and place it
  bin/rocket fit [PLAN...]    put in the modules, circuit wires and conditions the plans name
  bin/rocket launch           check and launch (--empty: without a satellite after the first; --force)
  bin/rocket satellite        see that a satellite is in the rocket (carried by a runner)
  bin/rocket auto [off]       the silo's "send to orbit automatically" checkbox
  bin/rocket hold | release   stop / allow the director's automatic launch
  bin/rocket home             send idle runners home (the director does it when it runs)
  bin/rocket tick             one pass of what the director does each minute (rocket.tick)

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
from .paths import write_atomic
from .oil import FluidPlan, PROTOS, check, footprint, register_sizes

ITEMS = oil.OIL_ITEMS + ["assembling-machine-2", "electric-furnace", "rocket-silo", "cargo-landing-pad",
                         "fast-inserter", "iron-chest", "steel-chest", "medium-electric-pole", "radar"]
ASM, CHEM, FURNACE, POLE = "assembling-machine-2", "chemical-plant", "electric-furnace", "medium-electric-pole"
INS, FAST, LONG = "inserter", "fast-inserter", "long-handed-inserter"

# --- where everything stands (tiles; y grows south) ------------------------------------------

MINE_X = (225, 249)            # the east copper patch (225..247, -7..20)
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
SAT = (126, 36)                # top-left of the satellite assembler (stage 2; kept free in stage 1)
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
        # Underground runs of the other plans: keep our pipe-to-grounds off those lines.
        for t, (fluid, item, d) in list(self.pipe.items()):
            if item != "pipe-to-ground" or t in self.tiles:
                continue
            dx, dy = STEP[OPPOSITE[d]]
            for k in range(1, self.UG + 1):
                u = (t[0] + dx * k, t[1] + dy * k)
                if u in self.pipe and self.pipe[u][1] == "pipe-to-ground" and self.pipe[u][2] == OPPOSITE[d]:
                    for j in range(1, k):
                        self.dive[(t[0] + dx * j, t[1] + dy * j)].add("x" if dx else "y")
                    break

    def can_ptg(self, t, fluid, facing, avoid=()):
        # Stricter than oil.py: no pipe-to-ground on any underground run, crossing ones
        # included (bin/oil check reads a crossing piece as a wrong partner).
        return not self.dive.get(t) and super().can_ptg(t, fluid, facing, avoid)

    # -- small pieces --

    def ins(self, x, y, drop, kind=INS):
        return self.add(kind, x, y, drop=drop)

    def pole(self, x, y):
        return self.add(POLE, x, y)

    def asm(self, x, y, recipe, dir="north", item=ASM):
        return self.machine(item, x, y, dir=dir, recipe=recipe)

    def chest_in(self, x, y, side, put=None, kind=INS, holds=None):
        """A chest feeding the machine tile-neighbour: the inserter at x,y drops away from
        `side`, the chest stands one tile further out on `side`."""
        dx, dy = STEP[side]
        self.ins(x, y, OPPOSITE[side], kind)
        extra = {"put": put} if put else {}
        if holds:
            extra["holds"] = holds   # filled by hand: a note for people and for the flow check
        self.add("iron-chest", x + dx, y + dy, **extra)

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
            p.belt([(end[0] - 1, by), (CU_X + 1, by)])                # ore straight into the furnace row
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
    for (ix, iy), side, item, _, _ in KIT_FEED:  # the hand-filled chests (bin/rocket kit fills them)
        p.chest_in(x + ix, a + iy, side, holds=item)
    p.ins(x + 9, a + 7, "south")                 # the silo comes out here
    p.add("iron-chest", x + 9, a + 8)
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
    p.belt([(hx, BANDS[0] + 6), (EC_X + 1, e1 + 1)])          # (they stop short of the iron column)
    p.belt([(hx, BANDS[1] + 6), (hx, e2 + 1), (EC_X + 1, e2 + 1)])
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
    # ...then south and west along y = 17, so the ground west of the circuit rows stays free (stage 2).
    p.belt([(EC_X - 3, e1 + 7), (EC_X - 3, e2 + 6), (mx - 2, e2 + 6), (mx - 2, e2 + 7), (mx, e2 + 7)], last="south")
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
    # The three product belts end at the silo's chests, passing the spot kept for the satellite
    # assembler (stage 2): LDS along its north side, rocket fuel and processing units south of it.
    sx, sy = SAT[0], SILO[1]                                  # 126
    p.held.update((SAT[0] + i, SAT[1] + j) for i in range(-1, 4) for j in range(-1, 4))
    p.belt([(SPINE - 5, t + 8), (sx + 1, t + 8), (sx + 1, sy + 1), (sx, sy + 1)])
    for row in (sy + 7, sy + 8):                              # processing units, rocket fuel: under the spine
        p.add("underground-belt", SPINE + 1, row, dir="west", ug="input")
        p.add("underground-belt", SPINE - 1, row, dir="west", ug="output")
        p.belt([(SPINE - 2, row), (sx, row)])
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
    p.belt([(PU_X - 2, PU_Y + 6), (SPINE + 4, PU_Y + 6), (SPINE + 4, sy + 7), (SPINE + 2, sy + 7)])
    p.belt([(RF_X - 2, RF_Y + 6), (SPINE + 4, RF_Y + 6), (SPINE + 4, sy + 8), (SPINE + 2, sy + 8)])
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
    for row in (1, 7, 8):                                      # LDS, processing units, rocket fuel
        p.ins(x + 11, y + row, "west", FAST)
        p.add("steel-chest", x + 10, y + row)                  # 48 stacks: 2400 LDS, 4800 units, 960 fuel
        p.ins(x + 9, y + row, "west", FAST)
    p.pole(x + 11, y + 2)
    p.pole(x + 11, y + 9)
    p.phase = 51
    p.add("rocket-silo", x, y, modules=dict(SILO_MODULES))   # fitted by bin/rocket fit, not by the builder


def power(p):
    """Poles that tie the strips together (each row brings its own poles). The steel row's
    poles are within reach of oil-east's pole at (170.5, -17.5): that is where the block
    joins the base's network."""
    p.phase = 5
    for t in ((FE_X + 3 * FE_N + 1, FE_Y[0] + 5),      # iron rows - steel row
              (PU_X + 3, MID_Y + 9),                    # AC strip - processing units
              (PU_X + 1, RF_Y - 1),                     # processing units - rocket fuel
              (CRACK + 7, LIGHT_ROW + 1),               # chemical plants - refineries
              (SPINE - 4, PU_Y)):                       # LDS row - silo chests
        p.pole(*t)


# --- the plans ---------------------------------------------------------------------------------

PARTS = [  # (plan, phases, description) in build order
    ("rocket-smelt", (5, 10, 11), "Rocket block 1/5: copper mine on the east patch (4 bands), 40 electric furnaces for copper, "
                               "24 for iron, 8 for steel, the iron ore inlet belt from (108,-16)."),
    ("rocket-oil", (30, 31, 32), "Rocket block 2/5: 4 refineries (advanced processing), heavy cracking, 5 solid fuel, "
                                 "2 plastic, sulfur and sulfuric acid plants, headers, 2 tanks, acid and light oil pipes to the rows."),
    ("rocket-rows", (20, 40, 41), "Rocket block 3/5: 8 cable-circuit-cable units, 6 advanced circuit, 8 low density structure, "
                                  "6 processing unit and 8 rocket fuel assemblers and every belt between them."),
    ("rocket-kit", (60, 61), "Rocket block 4/5: the silo's own ingredients made once (gears, pipes, engines, electric engines, "
                             "lubricant, concrete, the silo item) from hand-filled chests."),
    ("rocket-silo", (50, 51), "Rocket block 5/5: buffer chests for the three parts and the rocket silo (placed last)."),
]
LINKS = ["rocket-water", "rocket-crude"]
STAGE2 = ["rocket-satellite", "rocket-crack", "rocket-pad"]
ALL = [n for n, _, _ in PARTS] + LINKS + STAGE2


def write(p, name, description, keep):
    """Save the entities of p for which keep(phase) holds as plans/name.json (in phase order)."""
    picked = sorted((i for i in range(len(p.entities)) if keep(p.order[i])), key=lambda i: p.order[i])
    lines = ",\n".join("  " + json.dumps(p.entities[i], ensure_ascii=False) for i in picked)
    path = PLANS / f"{name}.json"
    write_atomic(path, '{\n "name": %s,\n "description": %s,\n "entities": [\n%s\n ]\n}\n' % (
        json.dumps(name), json.dumps(description, ensure_ascii=False), lines))
    return path, len(picked)


def stage1():
    """Stage 1, laid out as one block and saved as five plans."""
    p = Block("rocket-rows", "Rocket block", replaces=[n for n in ALL if n != "rocket-rows"])
    drills = smelting(p)
    rows(p)
    chemistry(p)
    belts(p)
    silo(p)
    kit(p)
    power(p)
    p.drills = drills
    return p


def link_water():
    """Water: an offshore pump on the lake and a pipe to the block's water header (about 60/s used)."""
    p = Block("rocket-water", link_water.__doc__)
    goals = p.network_goals("water", foreign="only", box=(CRACK, WATER_ROW, REFS[-1] + 5, WATER_ROW))
    for land, d, back in oil.offshore_spots(p, (60, 62))[:1]:
        p.machine("offshore-pump", *land, dir=d)
        p.connect((back, d), goals, "water", margin=30)
        p.wire(p.nearest_pole(*land, built=False), (land[0] - STEP[d][0] * 2, land[1] - STEP[d][1] * 2 + 1))
    return p


def link_crude():
    """Crude: a pipe from the block's crude header to the collector pipes of the east field (oil-east). Build it when the block may take the field's oil (see docs/rocket.md)."""
    p = Block("rocket-crude", link_crude.__doc__)
    goals = p.network_goals("crude-oil", foreign="only", box=oil.EAST_FIELD)
    p.connect(((REFS[0] + 2, CRUDE_ROW), "east"), goals, "crude-oil", margin=30)
    return p


# --- checks -------------------------------------------------------------------------------------

SMELT = {"iron-ore": "iron-plate", "copper-ore": "copper-plate", "iron-plate": "steel-plate", "stone": "stone-brick"}
INLETS = {ORE_IN: "iron-ore", COAL_IN: "coal"}
VEC = {"north": (0, -1), "south": (0, 1), "east": (1, 0), "west": (-1, 0)}


def flow_check(names, verbose=True, inlets=INLETS):
    """What the belts and inserters of the named plans carry, by following them: belt tiles pass
    their items on, inserters move what the machine in front of them wants, machines give their
    recipe's products, furnaces smelt what arrives, drills give the ore under them, chests
    hold what is put in or noted in `holds`. Reports inserters with nothing to pick from or
    drop to, belts that lead nowhere, and machines that do not get a solid ingredient."""
    from .world import World
    ents = [e for _, e in oil.load(names)]
    PROTOS.need({e["item"] for e in ents}, {e["recipe"] for e in ents if e.get("recipe")})
    world = World()
    at, belts = {}, {}
    for n, e in enumerate(ents):
        for t in footprint(e):
            if e["item"] in layout.BELTS:
                belts[t] = n
            elif PROTOS.entity(e["item"])["type"] not in ("electric-pole", "pipe", "pipe-to-ground"):
                at[t] = n
    problems = []

    def outs(t):
        e = ents[belts[t]]
        d = e.get("dir", "north")
        dx, dy = VEC[d]
        if e["item"] == "underground-belt" and e.get("ug") == "input":
            for k in range(1, 6):
                u = (t[0] + dx * k, t[1] + dy * k)
                if u in belts and ents[belts[u]]["item"] == "underground-belt" and ents[belts[u]].get("dir") == d:
                    return [u] if ents[belts[u]].get("ug") == "output" else []
            return []
        if e["item"] == "splitter":
            return [(u[0] + dx, u[1] + dy) for u in footprint(e)]
        return [(t[0] + dx, t[1] + dy)]

    def accepts(t, frm):
        if t not in belts:
            return False
        e = ents[belts[t]]
        d = e.get("dir", "north")
        came = (t[0] - frm[0], t[1] - frm[1])
        if e["item"] == "transport-belt":
            return came != (-VEC[d][0], -VEC[d][1]) or abs(came[0]) + abs(came[1]) > 1
        if e["item"] == "underground-belt" and e.get("ug") == "output":
            return abs(came[0]) + abs(came[1]) > 1   # only from its partner
        return came == VEC[d]

    nxt = {t: [o for o in outs(t) if accepts(o, t)] for t in belts}
    fed = defaultdict(int)
    for t, os_ in nxt.items():
        for o in os_:
            fed[o] += 1
    items = defaultdict(set)   # belt tile or entity index -> items
    for t, item in inlets.items():
        if t in belts:
            items[t].add(item)
    grabs, drops = defaultdict(list), defaultdict(list)
    inserters = []
    for n, e in enumerate(ents):
        kind = PROTOS.entity(e["item"])["type"]
        if kind == "inserter":
            reach = 2 if e["item"] == LONG else 1
            dx, dy = VEC[e["drop"]]
            t = (math.floor(e["x"]), math.floor(e["y"]))
            src, dst = (t[0] - dx * reach, t[1] - dy * reach), (t[0] + dx * reach, t[1] + dy * reach)
            for end, word in ((src, "pick from"), (dst, "drop to")):
                if end not in belts and end not in at:
                    problems.append(f"{e['item']} at {t}: nothing to {word} at {end}")
            inserters.append((src, dst))
            grabs[src].append(n)
            drops[dst].append(n)
        elif kind == "mining-drill" and e["item"] != "pumpjack":
            dx, dy = VEC[e.get("dir", "north")]
            t = (math.floor(e["x"]) + 2 * dx, math.floor(e["y"]) + 2 * dy)
            ore = Counter(world.ore.get((math.floor(e["x"]) + i, math.floor(e["y"]) + j), ("",))[0]
                          for i in range(-2, 3) for j in range(-2, 3))
            ore.pop("", None)
            if t in belts and ore:
                items[t].add(ore.most_common(1)[0][0])
            elif t not in belts:
                problems.append(f"drill at {t}: no belt in front")
        elif kind == "container":
            items[n].update((e.get("put") or {}).keys())
            if e.get("holds"):
                items[n].add(e["holds"])
    wants = {}
    for n, e in enumerate(ents):
        recipe = "rocket-part" if e["item"] == "rocket-silo" else e.get("recipe")
        if recipe:
            r = PROTOS.recipe(recipe)
            wants[n] = {i[1] for i in r["ingredients"] if i[0] == "item"}
            items[n].update(i[1] for i in r["products"] if i[0] == "item")
    got = defaultdict(set)
    for _ in range(400):
        changed = False
        for t, os_ in nxt.items():
            for o in os_:
                if not items[t] <= items[o]:
                    items[o] |= items[t]
                    changed = True
        for src, dst in inserters:
            have = items[src] if src in belts else items[at[src]] if src in at else set()
            if dst in belts:
                key, take = dst, have
            elif dst in at:
                key = at[dst]
                kind = PROTOS.entity(ents[key]["item"])["type"]
                if key in wants:
                    take = have & wants[key]
                    if not take <= got[key]:
                        got[key] |= take
                        changed = True
                    continue
                if kind == "furnace":
                    take = {SMELT[i] for i in have if i in SMELT}
                else:
                    take = have
            else:
                continue
            if not take <= items[key]:
                items[key] |= take
                changed = True
        if not changed:
            break
    for n, need in wants.items():
        missing = need - got[n]
        if missing:
            e = ents[n]
            problems.append(f"{e['item']} ({e.get('recipe', 'rocket-part')}) at ({e['x']}, {e['y']}) gets no {', '.join(sorted(missing))}")
    for n, e in enumerate(ents):
        if PROTOS.entity(e["item"])["type"] == "furnace" and not items[n]:
            problems.append(f"furnace at ({e['x']}, {e['y']}) gets nothing to smelt")
    # Chains: from every tile nothing flows into, downstream.
    chains = []
    for t in sorted(belts):
        if fed[t]:
            continue
        seen, todo, ends = set(), [t], []
        while todo:
            u = todo.pop()
            if u in seen:
                continue
            seen.add(u)
            if not nxt[u]:
                ends.append(u)
            todo += nxt[u]
        used = any(u in grabs for u in seen)
        filled = any(u in drops for u in seen) or any(u in inlets for u in seen) or any(items[u] for u in seen)
        chains.append((t, ends, len(seen), used, filled))
        if not used and not all(e in belts and fed[e] > 1 for e in ends):
            if not any(nxt[u] and any(fed[o] > 1 for o in nxt[u]) for u in seen):
                problems.append(f"belt from {t} to {ends}: no inserter takes from it and it joins nothing")
        if not filled:
            problems.append(f"belt from {t}: nothing is ever put on it")
    for t in belts:
        e = ents[belts[t]]
        if e["item"] == "underground-belt" and e.get("ug") == "input" and not outs(t):
            problems.append(f"underground belt at {t} has no exit")
        if len(items[t]) > 2:
            problems.append(f"belt at {t} carries {sorted(items[t])}")
    if verbose:
        mixed = Counter(tuple(sorted(items[t])) for t in belts)
        print(f"flow {', '.join(names)}: {len(belts)} belt tiles, {len(inserters)} inserters, {len(chains)} belt heads; "
              + (f"{len(problems)} problems" if problems else "ok"))
        for combo, n in sorted(mixed.items(), key=lambda c: -c[1]):
            print(f"  {n:5} tiles carry {' | '.join(combo) or '(nothing)'}")
        for pr in problems:
            print("  " + pr)
    return problems


def numbers():
    print((PLANS.parent / "docs" / "rocket.md").read_text(encoding="utf-8").split("## 建てる順番")[0])


def main():
    args = sys.argv[1:]
    quiet = "-q" in args
    flags = {a for a in args if a.startswith("-")}
    args = [a for a in args if not a.startswith("-")]
    if args and args[0] in ENDGAME_COMMANDS:
        return endgame_main(args, flags)
    if not args:
        print(__doc__)
        for name, _, text in PARTS:
            print(f"{name:18} {text}")
        for fn in (link_water, link_crude, satellite, crack, pad):
            print(f"{'rocket-' + fn.__name__.split('_')[-1]:18} {fn.__doc__}")
        return
    if args[0] == "numbers":
        return numbers()
    if args[0] == "belts":
        sys.exit(1 if flow_check(args[1:]) else 0)
    if args[0] == "check":
        names = [n for n in ALL if (PLANS / f"{n}.json").exists()]
        bad = check(names)
        bad += flow_check([n for n, _, _ in PARTS])
        if (PLANS / "rocket-satellite.json").exists():
            bad += flow_check([n for n, _, _ in PARTS] + ["rocket-satellite"])
        sys.exit(1 if bad else 0)
    if args[0] in ("all", "stage1"):
        p = stage1()
        if not quiet or p.problems:
            print(p.draw())
        if p.problems:
            raise SystemExit("rocket block: cannot lay this out:\n  " + "\n  ".join(p.problems))
        for name in LINKS + STAGE2:      # they are laid out again below, against the new block
            (PLANS / f"{name}.json").unlink(missing_ok=True)
        for name, phases, text in PARTS:
            path, n = write(p, name, text, lambda ph: ph in phases)
            print(path, n, "entities")
        print("copper drills:", p.drills, "bill:", dict(sorted(p.bill().items())))
        for fn in (link_water, link_crude):
            q = fn()
            if q.problems:
                print(q.draw())
                raise SystemExit(f"{q.name}: cannot lay this out:\n  " + "\n  ".join(q.problems))
            print(q.save(), len(q.entities), "entities:", q.bill())
    if args[0] in ("all", "stage2"):
        for name in STAGE2:
            (PLANS / f"{name}.json").unlink(missing_ok=True)
        for fn in (satellite, crack, pad):
            q = fn()
            if not quiet or q.problems:
                print(q.draw())
            if q.problems:
                raise SystemExit(f"{q.name}: cannot lay this out:\n  " + "\n  ".join(q.problems))
            print(q.save(), len(q.entities), "entities:", q.bill())


QX, QY = 127, 1               # stage 2: the battery / accumulator / solar corner west of the circuit rows
# The pad's top-left tile must have even coordinates: the game builds it on a 2x2 grid
# (build_grid_size = 2) and moves an odd position by one tile (seen with a ghost: asked for
# centre (-82,73), got (-82,74)), so the builder would never find it where the plan says.
PAD = (106, -216)              # top-left of the cargo landing pad (8x8), east of the science lanes' start
PAD_END = (101, -209)          # HAND-OFF: space science ends here heading north, into late2-military's lane x = 101


def satellite():
    """Stage 2: 2 battery plants around an accumulator assembler, 2 solar panel assemblers, the satellite assembler beside the silo's chests (radars from a hand-filled chest), taps for copper, steel and circuits."""
    p = Block("rocket-satellite", satellite.__doc__)
    # Row A (y 1..3): battery - accumulator - battery, iron plates straight off iron row B's belt (y = -1).
    p.phase = 70
    b1 = p.asm(QX, QY, "battery", "south", CHEM)
    p.asm(QX + 4, QY, "accumulator")
    b2 = p.asm(QX + 8, QY, "battery", "south", CHEM)
    p.ins(QX + 3, QY + 1, "east")
    p.ins(QX + 7, QY + 1, "west")
    for x in (QX + 1, QX + 5, QX + 9):
        p.ins(x, QY - 1, "south")                  # iron plate
    for x in (QX + 1, QX + 9):
        p.ins(x, QY + 3, "north")                  # copper from the copper|circuit belt (y = 5)
    p.ins(QX + 5, QY + 3, "south", LONG)           # accumulators onto the far belt (y = 6), its south lane
    # Row B (y 8..10): solar panels. Copper and circuits by long-handed inserter from y = 5,
    # steel from y = 12, panels onto y = 6 from the south: its north lane.
    for x in (QX + 4, QX + 12):
        p.asm(x, QY + 7, "solar-panel")
        p.ins(x, QY + 6, "south", LONG)
        p.ins(x + 1, QY + 6, "north")
        p.ins(x, QY + 10, "north")
    for t in ((QX + 3, QY - 1), (QX + 7, QY - 1), (QX + 3, QY + 3), (QX + 7, QY + 3), (QX + 7, QY + 8),
              (QX + 11, QY + 6), (QX + 11, QY + 10)):
        p.pole(*t)
    # Belts. Copper: the first circuit row's copper belt goes on under the iron column.
    p.phase = 71
    hx = EC_X - 3                                   # 145: the column the circuits already come down
    p.add("underground-belt", EC_X, EC_Y[0] + 1, dir="west", ug="input")
    p.add("underground-belt", EC_X - 2, EC_Y[0] + 1, dir="west", ug="output")
    p.add("transport-belt", hx, QY + 3, dir="south")                   # (145, 4): into the head from the north
    # Circuits: a splitter on the circuit belt's way south, its west half back north to the head.
    p.add("splitter", hx - 1, QY + 11, dir="south", replace=True)
    p.belt([(hx - 1, QY + 12), (hx - 2, QY + 12), (hx - 2, QY + 5), (hx, QY + 5)], last="north")
    p.belt([(hx, QY + 4), (QX + 1, QY + 4)])        # head (145, 5): copper on the north lane, circuits south
    p.belt([(QX + 13, QY + 5), (QX + 2, QY + 5)])   # accumulators|panels, west
    # Steel: a splitter on the steel column, its east half along y = 12.
    p.add("splitter", FE_X - 2, QY + 10, dir="south", replace=True)
    p.belt([(FE_X - 1, QY + 11), (QX + 12, QY + 11)])
    # Acid: under the two belts, then to the acid pipe of the processing units.
    p.phase = 72
    first = True
    for n in (b1, b2):
        t, _ = p.port_of(n, "sulfuric-acid")
        goals = p.network_goals("sulfuric-acid", foreign="only" if first else True)   # before the dive: not its own end
        oil._dive(p, t[0], t[1], t[1] + 3, "sulfuric-acid")
        p.pipe_to(((t[0], t[1] + 4), "north"), "sulfuric-acid", goals=goals, margin=35)
        first = False
    # The satellite assembler and its inserters; panels and accumulators come down the west side.
    p.phase = 73
    sx, sy = SAT
    p.asm(sx, sy, "satellite")
    p.ins(sx + 1, sy - 1, "south")                 # LDS from its belt (y = 34)
    p.ins(sx + 2, sy - 1, "south")                 # panels and accumulators from the end of their belt
    p.ins(sx + 1, sy + 3, "north")                 # processing units from y = 40
    p.ins(sx + 2, sy + 3, "north", LONG)           # rocket fuel from y = 41
    p.chest_in(sx + 3, sy + 1, "east", holds="radar")   # 5 per satellite: filled by hand (200 = 40 launches)
    p.ins(sx - 1, sy + 1, "west")                  # the satellite goes to a chest, then into the silo
    p.add("iron-chest", sx - 2, sy + 1)
    p.ins(sx - 3, sy + 1, "west")
    p.pole(sx + 3, sy - 1)
    p.phase = 74
    p.route((QX + 1, QY + 5), (sx + 2, sy - 2), last="south")
    return p


LIGHT_TANK = (187, 52)         # top-left of the light oil tank (rocket-oil)
CRACK2 = (193, 52)             # top-left of the light oil cracker (stage 2), east of the tanks
TANK_CAPACITY = 25000          # fluid a storage tank holds (game data)
CRACK_SHARE = 0.8              # the cracker's pump runs while the light oil tank is fuller than this share
CRACK_ABOVE = round(CRACK_SHARE * TANK_CAPACITY)


def crack():
    """Stage 2: one light oil cracker east of the tanks, fed through a pump that a red wire from the light oil tank enables above 20,000 (bin/rocket fit lays the wire and the condition; needs circuit-network). Gas for the batteries' acid without starving the rocket fuel."""
    p = Block("rocket-crack", crack.__doc__)
    x, y = CRACK2
    tx, ty = LIGHT_TANK
    p.phase = 80
    n = p.asm(x, y, "light-oil-cracking", "north", CHEM)
    (lx, ly), into = p.port_of(n, "light-oil")
    if into != "south":
        p.problems.append(f"light oil cracker: its light oil port faces {into}, the pump is laid for south")
    # The pump stands on the port itself: no pipe between it and the plant, so nothing can
    # join the far side to the header by accident.
    p.machine("pump", lx, ly - 1, dir="south", fluid="light-oil",
              wire={"to": [tx + 1.5, ty + 1.5], "color": "red"},
              condition={"signal": "light-oil", "signal_type": "fluid", "comparator": ">", "constant": CRACK_ABOVE})
    p.pole(x - 1, y - 1)
    p.pole(tx - 1, ty - 2)                       # a step from the solid fuel row's last pole
    p.phase = 81
    p.held.add((lx, ly - 2))                     # the pump's inlet: the other pipes keep off it
    p.pipe_to(p.port_of(n, "water"), "water", goals=p.network_goals("water", foreign=True), margin=40)
    p.pipe_to(p.port_of(n, "petroleum-gas"), "petroleum-gas", goals=p.network_goals("petroleum-gas", foreign=True), margin=30)
    p.held.discard((lx, ly - 2))
    goals = p.network_goals("light-oil", foreign=True, box=(tx - 4, ty - 4, tx + 4, ty + 4))
    if p.can_pipe((tx + 3, ty + 2), "light-oil"):
        goals[(tx + 3, ty + 2)] = "west"         # the tank's east port
    p.connect(((lx, ly - 2), "south"), goals, "light-oil", margin=12)
    return p


def pad():
    """Stage 2: the cargo landing pad (space science arrives there, not in the silo) beside the start of the science lanes, and a belt to the hand-off tile (101,-209) under late2-military's space lane."""
    p = Block("rocket-pad", pad.__doc__)
    x, y = PAD
    p.add("cargo-landing-pad", x, y)
    p.ins(x - 1, PAD_END[1], "west", FAST)
    p.belt([(x - 2, PAD_END[1]), PAD_END], last="north")
    p.add("small-electric-pole", x - 1, PAD_END[1] + 1)
    p.wire(p.nearest_pole(x - 1, PAD_END[1] + 1, built=False), (x - 1, PAD_END[1] + 1))
    return p


# --- the endgame: kit, silo, modules, satellite, launch ---------------------------------------
#
# Everything below reads the game with one bounded query (snapshot) and acts through one
# reserved worker at a time (RUNNERS). The decisions are pure functions of the snapshot
# (stage, kit_needs, launch_gate, decide), tested offline in tests/test_rocket.py.

RUNNERS = ["すばる", "ほくと"]   # the endgame's own workers: not builders, the foreman does not wait for them
ENDGAME = 4                       # the version of lua/modules/endgame.lua this file expects
PARTS_ITEMS = ("low-density-structure", "processing-unit", "rocket-fuel")
SILO_MODULES = {"productivity-module": 4}
KIT_ORDER = ["rocket-silo", "concrete", "electric-engine-unit", "engine-unit", "pipe", "iron-gear-wheel"]
# The kit's hand-filled chests: (inserter tile relative to KIT, side the chest is on, item,
# recipe of the machine it feeds, amount one silo takes). kit() lays them from this table.
KIT_FEED = [((1, -1), "north", "iron-plate", "iron-gear-wheel", 400),
            ((5, -1), "north", "steel-plate", "engine-unit", 200),
            ((9, -1), "north", "iron-plate", "pipe", 500),
            ((3, 5), "west", "electronic-circuit", "electric-engine-unit", 400),
            ((8, 7), "south", "steel-plate", "rocket-silo", 1000),
            ((10, 7), "south", "processing-unit", "rocket-silo", 200),
            ((15, 4), "east", "stone-brick", "concrete", 500),
            ((15, 6), "east", "iron-ore", "concrete", 100)]
LAUNCHING = ("launch_starting", "engine_starting", "arms_retract", "rocket_flying", "launch_started",
             "lights_blinking_close", "doors_closing")
KIT_EVERY, FIT_EVERY, SAT_EVERY = 300, 600, 180   # seconds between two tries of the same action


def hold_file():
    from .paths import RUNTIME
    return RUNTIME / "rocket-hold"


def sites():
    """Where the endgame's entities stand (centres, as the game gives them), from the same
    constants the plans are generated from."""
    x, y = SILO
    kx, ka = KIT
    feeds = []
    for (ix, iy), side, item, recipe, amount in KIT_FEED:
        dx, dy = STEP[side]
        feeds.append({"chest": [kx + ix + dx + 0.5, ka + iy + dy + 0.5], "item": item, "recipe": recipe, "amount": amount})
    return {"silo": [x + 4.5, y + 4.5],
            "buffers": {"low-density-structure": [x + 10.5, y + 1.5], "processing-unit": [x + 10.5, y + 7.5],
                        "rocket-fuel": [x + 10.5, y + 8.5]},
            "kit_box": [kx - 2, ka - 3, kx + 18, ka + 12], "kit_out": [kx + 9.5, ka + 8.5], "feeds": feeds,
            "sat_chest": [SAT[0] - 1.5, SAT[1] + 1.5], "sat_machine": [SAT[0] + 1.5, SAT[1] + 1.5],
            "pad": [PAD[0] + 4, PAD[1] + 4]}


SNAPSHOT_LUA = r'''
local p = helpers.json_to_table([==[
%s]==])
local s, f = game.surfaces[1], game.forces.player
local function contents(inv, out)
  out = out or {}
  if inv then
    for _, st in pairs(inv.get_contents()) do out[st.name] = (out[st.name] or 0) + st.count end
  end
  return out
end
local function items(e)
  local out = {}
  for i = 1, e.get_max_inventory_index() do contents(e.get_inventory(i), out) end
  return out
end
local function chest(c, kind)
  local e = s.find_entities_filtered{position = c, type = kind or "container", force = f}[1]
  return e and items(e) or false
end
local out = {tick = game.tick, launched = f.rockets_launched,
  finished = (game.finished or game.finished_but_continuing) and true or false,
  tech = {}, buffers = {}, feeds = {}, kit = {}, stack = {}, module = 0}
for _, n in ipairs(p.tech) do local t = f.technologies[n] out.tech[n] = t and t.researched or false end
for _, n in ipairs(p.items) do out.stack[n] = prototypes.item[n] and prototypes.item[n].stack_size or 0 end
out.slots = prototypes.entity["character"].get_inventory_size(defines.inventory.character_main) + f.character_inventory_slots_bonus
local silo = s.find_entities_filtered{type = "rocket-silo", position = p.silo, force = f}[1]
if silo then
  -- Each reading on its own: one that fails (no silo existed when this was written) leaves
  -- its default and a note in `errors`, and the rest still arrives.
  local names, machine, errors = {}, {}, {}
  for k, v in pairs(defines.rocket_silo_status) do names[v] = k end
  for k, v in pairs(defines.entity_status) do machine[v] = k end
  local function try(what, fn, default)
    local ok, v = pcall(fn)
    if ok and v ~= nil then return v end
    if not ok then errors[#errors + 1] = what .. ": " .. tostring(v) end
    return default
  end
  out.silo = {
    status = try("status", function() return names[silo.rocket_silo_status] end, "unknown"),
    parts = try("parts", function() return silo.rocket_parts end, 0),
    need = try("need", function() return silo.prototype.rocket_parts_required end, 100),
    machine = try("machine", function() return machine[silo.status] end, "unknown"),
    input = try("input", function() return contents(silo.get_inventory(defines.inventory.crafter_input)) end, {}),
    modules = try("modules", function() return contents(silo.get_module_inventory()) end, {}),
    slots = try("slots", function() return #silo.get_module_inventory() end, 0),
    cargo = try("cargo", function() return contents(silo.get_inventory(defines.inventory.rocket_silo_rocket)) end, {}),
    auto = try("auto", function() return silo.send_to_orbit_automatically end, false),
  }
  if #errors > 0 then out.silo.errors = errors end
end
for item, c in pairs(p.buffers) do out.buffers[item] = chest(c) end
for i, c in ipairs(p.feeds) do out.feeds[i] = chest(c) end
out.kit_out = chest(p.kit_out)
out.sat_chest = chest(p.sat_chest)
out.pad = chest(p.pad, "cargo-landing-pad")
local sat = s.find_entities_filtered{position = p.sat_machine, type = "assembling-machine", force = f}[1]
if sat then out.satellite = {recipe = sat.get_recipe() and sat.get_recipe().name or "none", items = items(sat)} end
local b = p.kit_box
for _, e in pairs(s.find_entities_filtered{area = {{b[1], b[2]}, {b[3], b[4]}}, type = "assembling-machine", force = f}) do
  local r = e.get_recipe()
  out.kit[#out.kit + 1] = {x = e.position.x, y = e.position.y, recipe = r and r.name or "none",
    crafting = e.is_crafting(), items = items(e)}
end
if storage.claude_source and storage.claude_source.endgame then
  pcall(function() out.module = remote.call("claude", "call", "endgame", "version") end)
end
rcon.print(helpers.table_to_json(out))
'''


def _dict(value):
    return value if isinstance(value, dict) else {}


def snapshot():
    """The state of the endgame in one read-only query (a handful of position lookups and the
    20x15 box of the kit): research, silo, buffer chests, kit machines and chests, satellite
    assembler and chest, landing pad, rockets launched."""
    from . import build
    here = sites()
    raw = sorted({f["item"] for f in here["feeds"]} | set(PARTS_ITEMS) | {"satellite", "rocket-silo"} | set(SILO_MODULES))
    payload = json.dumps({"tech": ["rocket-silo", "productivity-module", "circuit-network", "space-science-pack"],
                          "items": raw, "silo": here["silo"], "buffers": here["buffers"],
                          "feeds": [f["chest"] for f in here["feeds"]], "kit_out": here["kit_out"],
                          "kit_box": here["kit_box"], "sat_chest": here["sat_chest"],
                          "sat_machine": here["sat_machine"], "pad": here["pad"]})
    snap = build.lua_json(SNAPSHOT_LUA % payload)
    return tidy(snap)


def tidy(snap):
    """Lua's empty tables arrive as {} where a list is meant, and absent keys as nothing."""
    snap = dict(snap)
    for key in ("kit", "feeds"):
        if not isinstance(snap.get(key), list):
            snap[key] = list(_dict(snap.get(key)).values()) if snap.get(key) else []
    for key in ("tech", "buffers", "stack"):
        snap[key] = _dict(snap.get(key))
    silo = snap.get("silo") or None
    if silo:
        silo = dict(silo)
        for key in ("input", "modules", "cargo"):
            silo[key] = _dict(silo.get(key))
    snap["silo"] = silo
    snap.setdefault("launched", 0)
    return snap


def kit_recipes():
    """The kit's recipes from the game's prototypes: {recipe: {"in": {item: n}, "out": n}}."""
    PROTOS.need((), KIT_ORDER)
    out = {}
    for name in KIT_ORDER:
        r = PROTOS.recipe(name)
        out[name] = {"in": {i[1]: i[2] for i in r["ingredients"] if i[0] == "item"},
                     "out": next(p[2] for p in r["products"] if p[1] == name)}
    return out


def kit_census(snap, feeds=None, recipes=None):
    """(have, at) for kit_needs from a snapshot. have: every item in the kit's machines and
    its output chest, a craft under way counted as its product, a silo that stands (or a
    worker carrying one) as a rocket-silo. at: {recipe: {item: n}} = what the machine of that
    recipe and its hand-filled chests hold of each raw item."""
    feeds = feeds if feeds is not None else sites()["feeds"]
    have, at = Counter(), defaultdict(Counter)
    for m in snap["kit"]:
        for item, n in _dict(m.get("items")).items():
            have[item] += n
            at[m["recipe"]][item] += n
        if m.get("crafting") and m["recipe"] in KIT_ORDER:
            have[m["recipe"]] += recipes[m["recipe"]]["out"] if recipes else 1
    for item, n in _dict(snap.get("kit_out")).items():
        have[item] += n
    for feed, held in zip(feeds, snap["feeds"]):
        at[feed["recipe"]][feed["item"]] += _dict(held).get(feed["item"], 0)
    if snap.get("silo"):
        have["rocket-silo"] += 1
    have["rocket-silo"] += snap.get("carried", 0)
    return have, at


def kit_needs(have, at, recipes, target="rocket-silo"):
    """What still has to be carried to the kit for one silo: {(recipe, item): amount}.
    Netting from the top: what exists of a product (anywhere in the kit) is taken off the
    demand for it, the rest is made, and its ingredients are demanded in turn. A raw item
    (one no kit machine makes) is needed at the machine that uses it, less what that machine
    and its chests hold already."""
    demand, need = Counter({target: 1}), {}
    for name in KIT_ORDER:
        r = recipes[name]
        runs = math.ceil(max(0, demand[name] - have.get(name, 0)) / r["out"])
        for item, n in r["in"].items():
            if item in recipes:
                demand[item] += runs * n
            else:
                short = runs * n - _dict(at.get(name)).get(item, 0)
                if short > 0:
                    need[(name, item)] = short
    return need


def kit_ready(snap):
    """The six kit machines stand with their recipes."""
    return {m["recipe"] for m in snap["kit"]} >= set(KIT_ORDER)


def parts_possible(snap):
    """Rocket parts the buffer chests and the silo's own input can still make (without
    productivity), and the stock behind that."""
    stock = Counter()
    for item in PARTS_ITEMS:
        stock[item] = _dict(snap["buffers"].get(item)).get(item, 0) + ((snap.get("silo") or {}).get("input") or {}).get(item, 0)
    return min(stock[i] for i in PARTS_ITEMS) // 10, stock


def stage(snap):
    """Where the endgame stands: (name, what happens next)."""
    silo = snap.get("silo")
    if silo:
        status = silo["status"]
        won = "won; " if snap["launched"] else ""
        if status == "rocket_ready":
            return "ready", won + "the rocket stands ready: launch"
        if status in LAUNCHING:
            return "launching", won + f"the rocket is leaving ({status})"
        if status == "building_rocket":
            if snap["launched"] and not silo["parts"]:
                return "won", f"{snap['launched']} launched; the next rocket has 0 of {silo['need']} parts"
            return "parts", won + f"{silo['parts']} of {silo['need']} rocket parts"
        return "rising", won + f"all parts made, the rocket is being set up ({status})"
    if snap["launched"]:
        return "won", f"{snap['launched']} launched, but no silo stands at {sites()['silo']}"
    if _dict(snap.get("kit_out")).get("rocket-silo") or snap.get("carried"):
        return "place", "the silo item is made: place it (bin/rocket silo)"
    if not snap["tech"].get("rocket-silo"):
        return "research", "rocket-silo is not researched yet"
    if not kit_ready(snap):
        return "kit-build", "the kit's machines do not all stand: the foreman builds plans/rocket-kit.json"
    return "kit", "the kit makes the silo: keep its chests filled (bin/rocket kit)"


def launch_gate(snap, empty=False, force=False):
    """May the rocket be launched now? (ok, why). The first rocket goes empty (that wins the
    game); later ones only with a satellite in them unless `empty`; a satellite only with a
    landing pad to receive the science unless `force`."""
    silo = snap.get("silo")
    if not silo:
        return False, "no silo stands"
    if silo["status"] != "rocket_ready":
        return False, f"the rocket is not ready ({silo['status']}, {silo['parts']} of {silo['need']} parts)"
    if silo["cargo"].get("satellite"):
        if snap.get("pad") is False and not force:
            return False, "a satellite is loaded but no landing pad stands (build plans/rocket-pad.json; --force launches anyway)"
        return True, "ready with a satellite"
    if snap["launched"] and not empty:
        return False, "the rocket is empty: bin/rocket satellite first (or launch --empty)"
    return True, "ready (empty: the first launch wins the game)" if not snap["launched"] else "ready (empty)"


def decide(snap, workers, state, now, hold=False):
    """What to do in this pass: [(action, why)] with action one of kit, silo, fit, auto,
    satellite, launch. Pure: no game access. `state` remembers when an action was last tried."""
    last = state.setdefault("last", {})
    free = any(n not in workers for n in RUNNERS)
    name, _ = stage(snap)
    out = []

    def due(action, every):
        return now - last.get(action, -1e9) >= every

    silo = snap.get("silo")
    if name == "kit" and free and due("kit", KIT_EVERY):
        recipes = state.get("recipes") or kit_recipes()
        need = kit_needs(*kit_census(snap, recipes=recipes), recipes)
        if need:
            out.append(("kit", ", ".join(f"{n} {item} for {recipe}" for (recipe, item), n in sorted(need.items()))))
    if name == "place" and free and due("silo", 120):
        out.append(("silo", "the silo item is in the kit's output chest"))
    if silo and silo["status"] == "building_rocket" and free and due("fit", FIT_EVERY):
        short = {m: n - silo["modules"].get(m, 0) for m, n in SILO_MODULES.items() if silo["modules"].get(m, 0) < n}
        if short and snap["tech"].get("productivity-module") and silo.get("slots"):
            out.append(("fit", ", ".join(f"{n} {m}" for m, n in short.items()) + " missing in the silo"))
    if silo and snap["launched"] and snap.get("satellite"):
        # Stage 2: satellites go in by inserter and launch themselves; a worker helps when
        # the rocket has stood ready and empty for a while.
        if not silo.get("auto") and snap.get("pad") is not False:
            out.append(("auto", "satellite launches: send to orbit automatically"))
        if name == "ready" and not silo["cargo"].get("satellite"):
            since = state.setdefault("ready_since", now)
            if now - since >= SAT_EVERY and free and due("satellite", SAT_EVERY) and _dict(snap.get("sat_chest")).get("satellite"):
                out.append(("satellite", "the rocket is ready and empty, a satellite waits in its chest"))
        else:
            state.pop("ready_since", None)
    if name == "ready" and not hold:
        ok, why = launch_gate(snap)
        if ok:
            out.append(("launch", why))
    for action, _ in out:
        last[action] = now
    return out


# --- acting -------------------------------------------------------------------------------------

def ensure_loaded(snap=None):
    """Load lua/modules/endgame.lua into the game unless this version is there already."""
    from . import crew, rcon
    version = snap.get("module") if snap else None
    if version is None:
        version = rcon.lua('local v = 0 if storage.claude_source and storage.claude_source.endgame then '
                           'pcall(function() v = remote.call("claude", "call", "endgame", "version") end) end rcon.print(v)').strip()
    if str(version) != str(ENDGAME):
        crew.load("endgame")
    return True


def send(cmds):
    """Hand one order to a free runner (spawned at the builders' spot). Returns its name."""
    from . import build
    ensure_loaded()
    return build.start([(None, None, cmds)], RUNNERS)[0]


def act(what, **args):
    return {"type": "wait", "ticks": 600, "endgame": {"do": what, **args}}


def depot_stock(items):
    """The depots' stock as a build.Stock (one read-only query, shared with the builder)."""
    from . import build
    return build.Stock(build.survey({"name": "stock", "entities": []}, extra=sorted(items)))


def kit_orders(need, snap, stock, feeds=None, extra=None):
    """Commands that carry what the kit needs: from the depot chests first, then from the
    `extra` chests ({item: [(x, y, count)]}; by default the processing units waiting at the
    silo). One trip: at most what fits the inventory. Returns (commands, carried, short)."""
    from . import build
    here = sites()
    feeds = feeds if feeds is not None else here["feeds"]
    if extra is None:
        px, py = here["buffers"]["processing-unit"]
        extra = {"processing-unit": [(px, py, _dict(snap["buffers"].get("processing-unit")).get("processing-unit", 0))]}
    kit = build.Kit(stock)
    slots = max(10, snap.get("slots", 80) - 5)
    carried, short, others, drops = Counter(), Counter(), [], []
    for k, feed in enumerate(feeds):
        want = need.get((feed["recipe"], feed["item"]), 0)
        if want <= 0 or (k < len(snap["feeds"]) and snap["feeds"][k] is False):
            continue   # nothing needed there, or the chest is not built yet
        size = snap["stack"].get(feed["item"]) or 50
        room = (slots - sum(math.ceil(n / (snap["stack"].get(i) or 50)) for i, n in carried.items())) * size
        take = min(want, max(0, room))
        left = kit._take(feed["item"], take)
        got = take - left
        for x, y, count in extra.get(feed["item"], []) if left > 0 else []:
            more = min(left, count)
            if more > 0:
                others.append({"type": "walk", "x": x, "y": y, "radius": 4})
                others.append({"type": "take", "x": x, "y": y, "item": feed["item"], "count": more})
                got, left = got + more, left - more
        if got:
            carried[feed["item"]] += got
            drops.append((feed["chest"], feed["item"], got))
        if want - got > 0:
            short[feed["item"]] += want - got
    if not drops:
        return [], carried, short
    cmds = build.fetch(kit, tuple(drops[0][0])) + others
    for (x, y), item, n in drops:
        cmds.append({"type": "walk", "x": x, "y": y, "radius": 4})
        cmds.append({"type": "put", "x": x, "y": y, "item": item, "count": n})
    return cmds, carried, short


def do_kit(snap, dry=False):
    recipes = kit_recipes()
    need = kit_needs(*kit_census(snap, recipes=recipes), recipes)
    if not need:
        return "kit: nothing to carry"
    cmds, carried, short = kit_orders(need, snap, depot_stock({item for _, item in need}))
    text = ("carries " + ", ".join(f"{n} {i}" for i, n in carried.items()) if carried else "nothing to carry yet")
    if short:
        text += "; still short of " + ", ".join(f"{n} {i}" for i, n in short.items()) + " (not in the depots)"
    if any(held is False for held in snap["feeds"]):
        text += "; some kit chests are not built yet"
    if not cmds or dry:
        return "kit: " + ("a runner would carry" + text[7:] if carried else text)
    return f"kit: {send(cmds)} " + text


def do_silo(dry=False):
    """Take the silo item from the kit's output chest and place it."""
    from . import build
    here = sites()
    ent = {"item": "rocket-silo", "x": here["silo"][0], "y": here["silo"][1]}
    plan = {"name": "silo", "entities": [ent]}
    info = build.survey(plan)
    r = info["entities"][0]
    if r.get("exists"):
        return "silo: it stands already"
    if r.get("error"):
        raise SystemExit("silo: " + r["error"])
    spots = build.stands(plan, info, [0])
    ox, oy = here["kit_out"]
    cmds = [{"type": "walk", "x": ox, "y": oy, "radius": 4},
            {"type": "take", "x": ox, "y": oy, "item": "rocket-silo", "count": 1, "need": True}]
    cmds += build.orders(plan, info, build.Kit(build.Stock(info)), [0], spots)
    if dry:
        return "silo: would place it from " + json.dumps(spots[0])
    return f"silo: {send(cmds)} takes it from the kit's chest and places it"


FIT_LUA = r'''
local p = helpers.json_to_table([==[
%s]==])
local s, f = game.surfaces[1], game.forces.player
local function at(x, y, item)
  local proto = prototypes.item[item] and prototypes.item[item].place_result
  for _, e in pairs(s.find_entities_filtered{position = {x, y}, force = f}) do
    if e.type ~= "character" and (not proto or e.name == proto.name) then return e end
  end
end
local tech = f.technologies["circuit-network"]
local out = {circuits = tech and tech.researched or false, entities = {}}
for i, ent in ipairs(p) do
  local e = at(ent.x, ent.y, ent.item)
  local r = {exists = e ~= nil}
  if e then
    local b = e.bounding_box
    r.half = math.max(b.right_bottom.x - b.left_top.x, b.right_bottom.y - b.left_top.y) / 2
    r.modules = {}
    local mods = e.get_module_inventory()
    if mods then
      r.slots = #mods
      for _, st in pairs(mods.get_contents()) do r.modules[st.name] = (r.modules[st.name] or 0) + st.count end
    end
    if ent.wire then
      local other = at(ent.wire.to[1], ent.wire.to[2])
      r.other = other ~= nil
      local id = ent.wire.color == "green" and defines.wire_connector_id.circuit_green or defines.wire_connector_id.circuit_red
      local c1, c2 = e.get_wire_connector(id, false), other and other.get_wire_connector(id, false)
      r.wired = (c1 and c2 and c1.is_connected_to(c2)) and true or false
    end
    if ent.condition then
      local cb = e.get_control_behavior()
      local c = cb and cb.circuit_enable_disable and cb.circuit_condition
      r.condition = (c and c.first_signal and c.first_signal.name == ent.condition.signal
        and c.constant == ent.condition.constant and c.comparator == ent.condition.comparator) and true or false
    end
  end
  out.entities[i] = r
end
rcon.print(helpers.table_to_json(out))
'''
FIT_KEYS = ("modules", "wire", "condition")


def fit_orders(ents, info, kit):
    """Commands for what the standing entities still lack of their plan's `modules`, `wire`
    and `condition`, and notes about what cannot be done yet. Modules are reserved in `kit`
    (a build.Kit: depot chests, or hand-crafted). Returns (commands after the fetch, notes)."""
    cmds, notes = [], []
    for ent, r in zip(ents, info["entities"]):
        where = f"{ent['item']} at {ent['x']},{ent['y']}"
        if not r.get("exists"):
            notes.append(f"{where}: not built yet")
            continue
        walk = {"type": "walk", "x": ent["x"], "y": ent["y"], "radius": r.get("half", 0.5) + 3}
        todo = []
        for item, count in (ent.get("modules") or {}).items():
            count = min(count, r.get("slots") or 0)
            short = count - _dict(r.get("modules")).get(item, 0)
            if short > 0:
                problem = kit._obtain(item, short, True)
                if problem:
                    notes.append(f"{where}: {problem}")
                else:
                    kit.need[item] += short
                    todo.append(act("modules", x=ent["x"], y=ent["y"], item=item, count=count))
        if ent.get("wire") and not r.get("wired"):
            if not info.get("circuits"):
                notes.append(f"{where}: circuit-network is not researched (no wire yet)")
            elif not r.get("other"):
                notes.append(f"{where}: nothing stands at the other end of its wire yet")
            else:
                todo.append(act("wire", x=ent["x"], y=ent["y"], to=ent["wire"]["to"], color=ent["wire"].get("color", "red")))
        if ent.get("condition") and not r.get("condition"):
            if not info.get("circuits"):
                notes.append(f"{where}: circuit-network is not researched (no condition yet)")
            else:
                c = ent["condition"]
                todo.append(act("condition", x=ent["x"], y=ent["y"], signal=c["signal"],
                                signal_type=c.get("signal_type", "fluid"), comparator=c.get("comparator", ">"),
                                constant=c.get("constant", 0)))
        if todo:
            cmds += [walk] + todo
    return cmds, notes


def do_fit(names=None, dry=False):
    """Fit out what stands: the modules, circuit wires and conditions the plans name."""
    from . import build
    names = names or [n for n in ("rocket-silo", "rocket-crack") if (PLANS / f"{n}.json").exists()]
    ents = [e for n in names for _, e in oil.load([n]) if any(k in e for k in FIT_KEYS)]
    if not ents:
        return "fit: the plans name no modules, wires or conditions"
    info = build.lua_json(FIT_LUA % json.dumps(ents))
    if not isinstance(info.get("entities"), list):
        info["entities"] = []
    stock = depot_stock({m for e in ents for m in (e.get("modules") or {})})
    kit = build.Kit(stock)
    cmds, notes = fit_orders(ents, info, kit)
    text = "; ".join(notes)
    if not cmds:
        return "fit: nothing to do" + (f" ({text})" if text else "")
    first = next(c for c in cmds if c["type"] == "walk")
    cmds = build.fetch(kit, (first["x"], first["y"])) + cmds
    if dry:
        return f"fit: {sum(1 for c in cmds if c.get('endgame'))} actions" + (f" ({text})" if text else "")
    return f"fit: {send(cmds)} does {sum(1 for c in cmds if c.get('endgame'))} actions" + (f" ({text})" if text else "")


def do_auto(on=True):
    from . import crew
    ensure_loaded()
    x, y = sites()["silo"]
    return "auto: " + crew.call("auto", x, y, on, module="endgame")


def do_satellite(snap, dry=False):
    """See that a satellite gets into the rocket: by the plan's inserter when the silo sends to
    orbit automatically, else (or when that has not happened) carried by a runner."""
    silo = snap.get("silo")
    if not silo:
        raise SystemExit("satellite: no silo stands")
    if silo["cargo"].get("satellite"):
        return "satellite: one is in the rocket"
    if snap.get("pad") is False:
        raise SystemExit("satellite: no landing pad stands; build plans/rocket-pad.json first (the science lands there)")
    here = sites()
    waiting = _dict(snap.get("sat_chest")).get("satellite", 0)
    if not waiting:
        made = snap.get("satellite")
        raise SystemExit("satellite: none is made yet" + (
            f" (the assembler holds {made['items']})" if made else " (plans/rocket-satellite.json is not built)"))
    if silo["status"] != "rocket_ready":
        return f"satellite: {waiting} wait in the chest; the rocket is not ready ({silo['status']}, {silo['parts']} parts)"
    cx, cy = here["sat_chest"]
    sx, sy = here["silo"]
    cmds = [{"type": "walk", "x": cx, "y": cy, "radius": 4},
            {"type": "take", "x": cx, "y": cy, "item": "satellite", "count": 1, "need": True},
            {"type": "walk", "x": sx, "y": sy, "radius": 7.5},
            act("cargo", x=sx, y=sy, item="satellite")]
    if dry:
        return "satellite: would carry one from the chest to the rocket"
    return f"satellite: {send(cmds)} carries one from the chest into the rocket"


def do_launch(snap, empty=False, force=False, wait=120):
    """Launch when launch_gate allows it: LuaEntity.launch_rocket() on the silo (the launch
    button), then watch until the game counts the launch."""
    import time
    from . import crew
    ok, why = launch_gate(snap, empty, force)
    if not ok:
        raise SystemExit("launch: " + why)
    ensure_loaded(snap)
    x, y = sites()["silo"]
    out = crew.call("launch", x, y, module="endgame")
    if out != "launched":
        raise SystemExit(f"launch: the silo answered '{out}'")
    lines = [f"launch: ordered ({why})"]
    before, deadline = snap["launched"], time.time() + wait
    while wait and time.time() < deadline:
        time.sleep(5)
        now = snapshot()
        if now["launched"] > before:
            lines.append(f"launch: the game counts {now['launched']} rocket(s) launched"
                         + ("; the game is finished (victory)" if now.get("finished") else ""))
            break
    else:
        if wait:
            lines.append("launch: ordered, but not counted yet; look again with bin/rocket status")
    return "\n".join(lines)


def tick(state, now=None):
    """One pass of the endgame, for the director (once a minute): read the game, decide, act.
    Returns the lines to log. Nothing happens while runtime/rocket-hold exists except reading."""
    import time
    from . import crew
    now = time.time() if now is None else now
    mine = state.setdefault("endgame", {})   # ("rocket" is agent/autopilot.py's)
    snap = snapshot()
    lines = []
    name, text = stage(snap)
    if (name, snap["launched"]) != mine.get("stage"):
        mine["stage"] = (name, snap["launched"])
        lines.append(f"{name}: {text}")
    if name == "research" and not snap["kit"]:
        return lines   # nothing of the endgame exists yet
    workers = crew.status()
    for action, why in decide(snap, workers, mine, now, hold=hold_file().exists()):
        try:
            if action == "kit":
                lines.append(do_kit(snap))
            elif action == "silo":
                lines.append(do_silo())
            elif action == "fit":
                lines.append(do_fit(["rocket-silo"]))
            elif action == "auto":
                lines.append(do_auto(True))
            elif action == "satellite":
                lines.append(do_satellite(snap))
            elif action == "launch":
                lines.append(do_launch(snap, wait=0))
        except (Exception, SystemExit) as problem:
            lines.append(f"{action} failed: {' '.join(str(problem).split())[:300]}")
    return lines


def status_text(snap, workers=None):
    """The lines of bin/rocket status."""
    name, text = stage(snap)
    silo = snap.get("silo")
    lines = [f"stage: {name} - {text}",
             "research: " + ", ".join(f"{t} {'done' if done else 'NOT done'}" for t, done in snap["tech"].items())]
    if silo:
        lines.append(f"silo: {silo['status']}, {silo['parts']} of {silo['need']} parts, machine {silo.get('machine')}, "
                     f"modules {silo['modules'] or 'none'}, cargo {silo['cargo'] or 'empty'}, "
                     f"send to orbit automatically {'on' if silo.get('auto') else 'off'}")
    else:
        lines.append("silo: not placed")
    if silo and silo.get("errors"):
        lines.append("silo: some readings FAILED (report this): " + "; ".join(silo["errors"]))
    n, stock = parts_possible(snap)
    lines.append("parts stock (chests + silo): " + ", ".join(f"{stock[i]} {i}" for i in PARTS_ITEMS) + f" = {n} more parts")
    if not silo:
        if snap["kit"]:
            have, at = kit_census(snap)   # (a craft under way counts as 1 here)
            made = {r: have[r] for r in KIT_ORDER if have[r]}
            lines.append(f"kit: {len(snap['kit'])} machines, {'all recipes set' if kit_ready(snap) else 'NOT complete'}; made so far {made or 'nothing'}")
            for feed, held in zip(sites()["feeds"], snap["feeds"]):
                lines.append(f"  chest {feed['chest']} {feed['item']} for {feed['recipe']}: "
                             + ("not built" if held is False else str(_dict(held).get(feed["item"], 0))))
            try:
                recipes = kit_recipes()
                need = kit_needs(*kit_census(snap, recipes=recipes), recipes)
                lines.append("kit still needs: " + (", ".join(f"{n} {item} ({recipe})" for (recipe, item), n in sorted(need.items())) or "nothing"))
            except Exception as problem:   # the recipes are read from the game the first time
                lines.append(f"kit needs: unknown ({problem})")
        else:
            lines.append("kit: not built")
    if snap.get("satellite") or snap.get("sat_chest"):
        lines.append(f"satellite: assembler {snap.get('satellite') or 'not built'}, chest {snap.get('sat_chest') or 'empty'}")
    lines.append("landing pad: " + ("not built" if snap.get("pad") is False else f"stands, holds {snap.get('pad') or 'nothing'}"))
    lines.append(f"rockets launched: {snap['launched']}" + ("; game finished (victory)" if snap.get("finished") else ""))
    lines.append(f"endgame module: {'loaded' if str(snap.get('module')) == str(ENDGAME) else 'not loaded (loads itself on first use)'}"
                 + ("; HOLD is on (no automatic launch)" if hold_file().exists() else ""))
    if workers is not None:
        out = {n: workers[n] for n in RUNNERS if n in workers}
        for n, w in out.items():
            lines.append(f"runner {n}: {w.get('doing') or 'idle'} at {w['x']},{w['y']}, {w['queued']} queued"
                         + (f", ERROR {w['error']}" if w.get("error") else ""))
    ok, why = launch_gate(snap)
    lines.append(("READY TO LAUNCH: bin/rocket launch" if ok else "not launching: " + why))
    return lines


def go_home():
    """Send idle runners home (the director does this by itself when it runs)."""
    from . import crew, director
    out = []
    for name, w in crew.status().items():
        if name in RUNNERS and not w.get("doing") and not w["queued"]:
            cmds, at = [], None
            for depot in director.returns():
                if depot["stand"] != at:
                    at = depot["stand"]
                    cmds.append({"type": "walk", "x": at[0], "y": at[1], "radius": 1})
                cmds.append({"type": "store", "x": depot["chest"][0], "y": depot["chest"][1], "skip": True})
            crew.order(name, cmds + [{"type": "leave"}], True)
            out.append(name)
    return "home: " + (", ".join(out) or "no idle runner")


def endgame_main(args, flags):
    from . import crew
    cmd = args[0]
    dry = "--dry" in flags
    if cmd == "load":
        crew.load("endgame")
        return print("endgame module loaded")
    if cmd == "hold":
        hold_file().write_text("held\n")
        return print("hold: on; the director will not launch (bin/rocket release)")
    if cmd == "release":
        hold_file().unlink(missing_ok=True)
        return print("hold: off")
    if cmd == "home":
        return print(go_home())
    if cmd == "fit":
        return print(do_fit(args[1:] or None, dry=dry))
    if cmd == "auto":
        return print(do_auto(args[1:] != ["off"]))
    snap = snapshot()
    if cmd == "status":
        print("\n".join(status_text(snap, crew.status())))
    elif cmd == "kit":
        print(do_kit(snap, dry=dry))
    elif cmd == "silo":
        if not snap.get("silo") and not _dict(snap.get("kit_out")).get("rocket-silo") and not dry:
            raise SystemExit("silo: no silo item in the kit's output chest yet (bin/rocket status shows what the kit needs)")
        print(do_silo(dry=dry))
    elif cmd == "satellite":
        print(do_satellite(snap, dry=dry))
    elif cmd == "launch":
        if dry:
            ok, why = launch_gate(snap, "--empty" in flags, "--force" in flags)
            if not ok:
                raise SystemExit("launch: " + why)
            return print("launch: would launch: " + why)
        print(do_launch(snap, empty="--empty" in flags, force="--force" in flags))
    elif cmd == "tick":
        print("\n".join(tick({})) or "tick: nothing to do")


ENDGAME_COMMANDS = ("status", "kit", "silo", "fit", "auto", "satellite", "launch", "hold", "release", "home", "load", "tick")
