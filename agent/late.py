"""Late science: production (purple) and utility (yellow) packs, then military packs and a
seven-pack lab block. Generated from code like agent/oil.py and agent/blue.py.

  bin/late                  list the plans
  bin/late all [-q]         generate every plan in build order, draw, check
  bin/late stage1 | stage2  only that stage (stage 2 needs stage 1's files)
  bin/late check            overlaps, fluids, power of all our plans (oil-advanced is context)
  bin/late needs            research and electric load of each plan (one small read-only query each)
  bin/late rates [N]        the numbers: machines and flows for N packs a minute (default 19.3)
  bin/late mil-pack [--dry] military packs now (band -206, not part of the stages; see mil_pack)

Stage 1 (docs/late.md): three pack machines each = 19.3 packs/min. Bands west of the bus,
tops -221 .. -281, every band one row of machines with four belts (N2, N1, S1, S2):

  top   plan             machines                                           makes
  -221  purple-circuits  6 x [cable > circuit < cable]                      circuits -> lane 77
  -233  purple-circuits  6 x [red circuit < cable > red circuit]            red circuits -> pair lane 74
  -245  purple-pack      2 x [gear > engine < pipe], [rail < stick > rail], engines -> lane 83,
                         3 x [furnace > PACK < module]                      packs west
  -257  yellow-lds       7 x low density structure                          -> pair lane 86
  -269  yellow-chem      sulfuric acid plant, battery plant                 batteries -> pair lane 80
  -281  yellow-pack      3 x [electric engine > frame > PACK < processing unit]   packs west

`a > b` is an inserter putting a's product straight into b: no belt, and one inserter does
the work of two. A "pair lane" carries two items, one on each side of the belt; it starts
at a T where the two feeders meet head-on and both side-load (see Yard.pair).

Stage 2: late2-military (band -293, 4 pack machines = 36/min) and late2-labs (bands -305 and
-317, 16 labs each, seven packs on four belts: red|green, blue, military|space,
purple|yellow).
"""
import json
import math
import sys

from . import layout, oil
from .layout import OPPOSITE, PLANS
from .blue import over_stale
from .paths import RUNTIME

FE, CU, STEEL, STONE, BRICK = "iron-plate", "copper-plate", "steel-plate", "stone", "stone-brick"
PLASTIC, SULFUR, COAL = "plastic-bar", "sulfur", "coal"
CABLE, EC, AC = "copper-cable", "electronic-circuit", "advanced-circuit"
AM2, CHEM, LAB = "assembling-machine-2", "chemical-plant", "lab"
INS, FAST, LONG, POLE = "inserter", "fast-inserter", "long-handed-inserter", "small-electric-pole"
RED, GREEN, BLUE = "automation-science-pack", "logistic-science-pack", "chemical-science-pack"
PURPLE, YELLOW, MIL, SPACE = ("production-science-pack", "utility-science-pack", "military-science-pack",
                              "space-science-pack")

ROW_EAST = 4                 # east edge of every row, as in base.factory()
SOUTH = -210                 # our ground starts north of this row
# Lanes of the bus we take from (x as base.py, oil.py and blue.py lay them).
# Iron comes off the second iron lane x = 59 (east-iron-1 brings its plates to (59,-152)):
# lane 8 is used up by red, green, blue and the steel furnaces (docs/roadmap.md).
SOURCE = {FE: 59, CU: 11, RED: 29, GREEN: 32, PLASTIC: 35, SULFUR: 38, STEEL: 41, BRICK: 44}
UNLAID = -142                # where a lane nobody has laid yet (bricks) is taken to begin
BUS_COLUMNS = range(8, 60, 3)
# Our lanes, x >= 62. A name with | is a pair lane: west item | east item.
STONE_X, SB_X, SF_X, CE_X, EC_X, EB_X, ENGINE_X, LS_X = 62, 65, 68, 74, 77, 80, 83, 86
FC_X, COAL_X, SC_X, MS_X, SPACE_X = 89, 92, 95, 98, 101           # stage 2
TOP = {"ec": -221, "ac": -233, "purple": -245, "lds": -257, "chem": -269, "yellow": -281,
       "military": -293, "labs": -305}
TRUNK = -70                  # column where purple|yellow run south to the old labs
YELLOW_COL = TRUNK - 2       # yellow packs come south here to the T
BRANCH_COL = TRUNK - 4       # stage 2: purple|yellow north to the new labs
BLUE_COL = TRUNK - 6         # stage 2: blue packs north to the new labs
LAB_BANDS, LABS_PER_BAND = 2, 16
BLUE_ROW = -190              # blue-pack's pack belt (its S1), which stage 2 splits
GROUND = RUNTIME / "late-ground.json"   # cliffs, trees, rocks north of the charted map

STAGE1 = ["purple-labs", "purple-circuits", "purple-pack", "yellow-lds", "yellow-chem", "yellow-pack"]
STAGE2 = ["late2-military", "late2-labs"]
NAMES = STAGE1 + STAGE2
DOC = {
    "purple-labs": "Fourth pack belt (S2) of the old labs: a long-handed inserter per lab, both rows fed from the west column x = -70 (purple on one side of the belt, yellow on the other).",
    "purple-circuits": "Bands -221 and -233: 12 cable + 6 circuit machines and 6 cable + 12 advanced-circuit machines, cable inserted directly; circuit lane x = 77, pair lane advanced circuit | circuit x = 74.",
    "purple-pack": "Band -245: engines (lane x = 83), rails, electric furnaces, productivity modules and 3 production science pack machines; pair lanes steel|brick x = 65 and iron|stone x = 68, stone lane x = 62; packs leave west through a buffer chest.",
    "yellow-lds": "Band -257: 7 machines make low density structure; pair lane structure | steel x = 86.",
    "yellow-chem": "Band -269: sulfuric acid plant and battery plant, water by pipe from the oil block; pair lane battery | engine x = 80.",
    "yellow-pack": "Band -281: 3 x electric engine > robot frame > utility science pack < processing unit; lubricant by pipe, acid from the chem band; packs leave west through a buffer chest.",
    "late2-military": "Stage 2, band -293: magazines > piercing rounds, 4 x grenade > military science pack < wall; coal lane x = 92, pair lanes iron|coal x = 89, steel|copper x = 95, military|space x = 98 (space packs arrive on lane x = 101).",
    "late2-labs": "Stage 2, bands -305 and -317: 32 labs taking seven packs from four belts (red|green, blue, military|space, purple|yellow).",
    "mil-pack": "Military science now (band -206, between blue-pack and purple-circuits): magazines > piercing rounds, 2 x grenade > military pack < wall, about 15 packs/min; coal by a branch off coal-1's belt; packs through a buffer chest onto the free lane of blue-pack's pack belt, so every old lab gets them.",
}


# ---------------------------------------------------------------- the plan and the bus

class LatePlan(oil.FluidPlan):
    """A FluidPlan that also knows the ground north of the charted map (read once from the
    game into runtime/late-ground.json) and sees oil-advanced's pipes even while the plans
    it replaces are still there (our lubricant comes from its tank)."""

    def __init__(self, name, done):
        oil.register_sizes([CHEM, AM2, LAB, FAST, "iron-chest", "pump"])
        ours = set(NAMES) | {name}
        self.done = done
        super().__init__(name, DOC[name], reserve=[q.stem for q in PLANS.glob("*.json") if q.stem not in ours] + done)
        if GROUND.exists():
            for kind, typ, x1, y1, x2, y2 in json.loads(GROUND.read_text())["entities"]:
                for tx in range(math.floor(x1), math.ceil(x2)):
                    for ty in range(math.floor(y1), math.ceil(y2)):
                        if (tx, ty) not in self.world.solid:
                            self.world.solid[(tx, ty)] = kind
                            if typ in ("tree", "simple-entity"):
                                self.world.wild.add((tx, ty))

    def _foreign(self):
        ents = [e for _, e in oil.load(context(*[n for n in NAMES if n not in self.done]))]   # not our later plans' old files
        nets, _ = oil.fluid_networks(ents)
        fluid_of = {}
        for net in nets:
            fs = [f for f in net["fluids"] if f]
            for n, _ in net["members"]:
                fluid_of[n] = fs[0] if len(fs) == 1 else "?"
        for n, e in enumerate(ents):
            fl = oil.box_fluids(e)
            for box, tile, d, kind, _ in oil.connections(e):
                if e["item"] in oil.PIPES:
                    if kind == "normal":
                        self.pipe[tile] = (e.get("fluid") or fluid_of.get(n, "?"), e["item"], e.get("dir", "north"))
                elif kind == "normal":
                    dx, dy = layout.STEP[d]
                    self.port[(tile[0] + dx, tile[1] + dy)] = (fl.get(box) or e.get("fluid") or "?", OPPOSITE[d])
        for t, name in self.world.solid.items():
            if t not in self.pipe and (name in oil.PIPES or name in ("boiler", "steam-engine", "offshore-pump", "storage-tank")):
                self.pipe[t] = ("?", "pipe", "north")
        # Nothing of ours goes on the line of another plan's underground pipe.
        at = {oil.footprint(e)[0]: e for e in ents if e["item"] == "pipe-to-ground"}
        for (x, y), e in at.items():
            dx, dy = layout.STEP[OPPOSITE[e.get("dir", "north")]]
            for k in range(1, 11):
                other = at.get((x + dx * k, y + dy * k))
                if other is not None and other.get("dir") == OPPOSITE[e.get("dir", "north")]:
                    for j in range(1, k):
                        self.dive[(x + dx * j, y + dy * j)].update("xy")
                    break

    def can_ptg(self, t, fluid, facing, avoid=()):
        return super().can_ptg(t, fluid, facing, avoid) and not self.dive.get(t)

    def _under_clear(self, a, b, axis):
        """As FluidPlan, and never under a pipe-to-ground of either axis (the checker and,
        maybe, the game take the first one on the line)."""
        if not super()._under_clear(a, b, axis):
            return False
        dx, dy = (b[0] > a[0]) - (b[0] < a[0]), (b[1] > a[1]) - (b[1] < a[1])
        t = (a[0] + dx, a[1] + dy)
        while t != b:
            if (t in self.pipe and self.pipe[t][1] == "pipe-to-ground") or self.dive.get(t):
                return False
            t = (t[0] + dx, t[1] + dy)
        return True


def context(*skip):
    """Every plan file but `skip`; of a plan and the plans it replaces, the later version."""
    files = {q.stem: json.loads(q.read_text(encoding="utf-8")).get("replaces", []) for q in sorted(PLANS.glob("*.json"))}
    gone = {r for rep in files.values() for r in rep}
    return [n for n in files if n not in gone and n not in skip]


def lane_heads():
    """x -> row of the next free tile north, from the north-running belts of the other plans."""
    top = {}
    for q in sorted(PLANS.glob("*.json")):
        if q.stem in NAMES:
            continue
        for e in json.loads(q.read_text(encoding="utf-8"))["entities"]:
            if e.get("dir") != "north" or e["item"] not in ("transport-belt", "underground-belt", "splitter"):
                continue
            y = round(e["y"] - 0.5)
            xs = [round(e["x"] - 1), round(e["x"])] if e["item"] == "splitter" else [round(e["x"] - 0.5)]
            for x in xs:
                top[x] = min(top.get(x, 0), y)
    return {x: top[x] - 1 if x in top else UNLAID for x in SOURCE.values()}


class Yard:
    """The bus as we continue it: lanes (name -> [x, next free row north]) across all our
    plans, and the belts between lanes and rows. `p` is the plan being laid out."""

    def __init__(self):
        heads = lane_heads()
        self.lanes = {item: [x, heads[x]] for item, x in SOURCE.items()}
        self.p = None
        self.flow = {}   # lane name -> what it is asked for, items/min (for the docs)

    def use(self, p):
        self.p = p
        for x in BUS_COLUMNS:                     # the others' lanes may still grow north
            p.held.update((x, y) for y in range(-340, SOUTH + 1))
        for x, head in self.lanes.values():
            p.held.update((x, y) for y in range(-340, head + 1))
        # The stone lane (laid by purple-pack, x = 62 from SOUTH to its T at -227): the belts
        # that cross it going east, in every plan, dive under it.
        p.held.update((STONE_X, y) for y in range(TOP["ac"] + 6, SOUTH + 1))

    def extend(self, name, to):
        """Lay the lane north up to row `to` (inclusive)."""
        x, head = self.lanes[name]
        if to > head:
            return
        self.p.held.difference_update((x, y) for y in range(to, head + 1))
        if to == head:
            self.p.add("transport-belt", x, head, dir="north")
        else:
            self.p.route((x, head), (x, to), straight=True, dive_first=True)
        self.lanes[name][1] = to - 1

    def start(self, name, x, row):
        """A lane beginning with a north belt at (x, row)."""
        self.p.held.discard((x, row))
        self.p.add("transport-belt", x, row, dir="north")
        self.lanes[name] = [x, row - 1]
        self.p.held.update((x, y) for y in range(-340, row))

    def tap_w(self, name, row, x_end):
        """Split the lane and run the branch west along `row` to x_end (Bus.tap)."""
        p, x = self.p, self.lanes[name][0]
        self.extend(name, row + 2)
        p.held.discard((x, row + 1))
        p.add("splitter", x - 1, row + 1, dir="north")
        self.lanes[name][1] = row
        p.route((x - 1, row), (x_end, row), last="west", straight=True)

    def tap_e(self, name, row, x_end, last="east"):
        """Split the lane and run the branch east along `row` to x_end."""
        p, x = self.p, self.lanes[name][0]
        self.extend(name, row + 2)
        p.held.discard((x, row + 1))
        p.add("splitter", x, row + 1, dir="north")
        self.lanes[name][1] = row
        p.route((x + 1, row), (x_end, row), last=last, straight=True)

    def turn_w(self, name, row, x_end):
        """The lane ends: it turns west at `row` and runs to x_end."""
        x = self.lanes[name][0]
        self.extend(name, row + 1)
        self.p.held.discard((x, row))
        self.p.belt([(x, row), (x_end, row)])
        del self.lanes[name]

    def east(self, row, x_from, x_to, last="east"):
        """A product belt from the west end of a row east along `row` (under the lanes)."""
        self.p.route((x_from, row), (x_to, row), last=last, straight=True)

    def pair(self, name, x, row, loop=False):
        """The T where a pair lane starts: a north belt at (x, row) with nothing behind it,
        fed from the west by a belt on (x-1, row) heading east and from the east by a belt on
        (x+1, row) heading west. Both side-load, so each keeps to its own side of the lane:
        the west feeder's item on the west side. The caller lays the feeders; with `loop`
        the east feeder is one that arrives from the west along row+1 and ends heading north
        on (x+2, row+1): the loop round the T is laid here."""
        if loop:
            self.p.add("transport-belt", x + 2, row, dir="west")
            self.p.add("transport-belt", x + 1, row, dir="west")
        self.start(name, x, row)


# ---------------------------------------------------------------- rows

class Band:
    """One band: machines on rows y+3..y+5, inserters on y+2 and y+6, belts N2 = y, N1 = y+1,
    S1 = y+7, S2 = y+8. Units are placed from the bus westwards."""

    def __init__(self, p, y):
        self.p, self.y = p, y
        self.x = ROW_EAST + 1          # next unit ends at x - 1
        self.west = ROW_EAST
        self.rows = {"N2": y, "N1": y + 1, "S1": y + 7, "S2": y + 8}
        self.reach = {}                # belt -> westmost tile an inserter uses

    def unit(self, width, gap=0):
        self.x -= width + gap
        self.west = self.x
        return self.x

    def machine(self, x, recipe, item=AM2, dir="north"):
        if item == CHEM or dir != "north":
            self.p.machine(item, x, self.y + 3, dir=dir, recipe=recipe)
        else:
            self.p.add(item, x, self.y + 3, **({"recipe": recipe} if recipe else {}))

    def take(self, belt, x, kind=None):
        """An inserter at column x taking from `belt` into the machine."""
        far = belt in ("N2", "S2")
        self.p.add(kind or (LONG if far else INS), x, self.y + (2 if belt[0] == "N" else 6),
                   drop="south" if belt[0] == "N" else "north")
        self.reach[belt] = min(self.reach.get(belt, x), x)

    def give(self, belt, x, kind=None):
        far = belt in ("N2", "S2")
        self.p.add(kind or (LONG if far else INS), x, self.y + (2 if belt[0] == "N" else 6),
                   drop="north" if belt[0] == "N" else "south")
        self.reach[belt] = min(self.reach.get(belt, x), x)

    def pass_(self, x, to, kind=INS):
        """An inserter in the gap column x handing over between the machines beside it."""
        self.p.add(kind, x, self.y + 4, drop=to)

    def poles(self, grid):
        """Small poles on free tiles of the inserter rows until every machine and inserter
        of the band is in a supply area, wired to each other and to `grid` (a pole tile)."""
        p, y = self.p, self.y
        lo, hi = self.west - 1, ROW_EAST + 1
        need = []
        for e in p.entities:
            proto = oil.PROTOS.entity(e["item"])
            if not proto or not proto["electric"] or proto["type"] == "electric-pole":
                continue
            if y + 2 <= e["y"] <= y + 7 and lo <= e["x"] <= hi + 1:
                need.append((e["x"] + proto["box"][0], e["y"] + proto["box"][1], e["x"] + proto["box"][2], e["y"] + proto["box"][3]))
        spots = [(x, yy) for x in range(lo, hi + 1) for yy in (y + 2, y + 6) if p._can(x, yy)]
        covers = lambda s, b: b[0] < s[0] + 3 and b[2] > s[0] - 2 and b[1] < s[1] + 3 and b[3] > s[1] - 2
        placed = []
        while need:
            best = max(spots, key=lambda s: (sum(covers(s, b) for b in need), s[0]), default=None)
            if best is None or not any(covers(best, b) for b in need):
                p.problems.append(f"band {y}: no pole spot for {need[0]}")
                break
            p.add(POLE, *best)
            placed.append(best)
            spots.remove(best)
            need = [b for b in need if not covers(best, b)]
        placed.sort()
        for a, b in zip(placed, placed[1:]):
            if math.dist(a, b) > 7.5:
                p.wire(a, b)
        if placed:
            p.wire(grid, (6, y + 5))
            p.wire((6, y + 5), placed[-1])
        return (6, y + 5)


def line(p, x1, x2, row):
    """A belt east along `row` from x1 to x2 that goes underground only where something
    stands, and no further: every free tile gets a piece an inserter can take from."""
    x = x1
    while x <= x2:
        if not p._can(x, row):
            p.problems.append(f"belt line on row {row}: {x} is blocked and nothing dives from before it")
            return
        if x < x2 and not p._can(x + 1, row):
            e = x + 2
            while e <= x + 5 and not (p._can(e, row) and (e == x2 or p._can(e + 1, row))):
                e += 1
            if e > x + 5:
                p.problems.append(f"belt line on row {row}: cannot dive from {x}")
                return
            p.add("underground-belt", x, row, dir="east", ug="input")
            p.add("underground-belt", e, row, dir="east", ug="output")
            x = e + 1
        else:
            p.add("transport-belt", x, row, dir="east")
            x += 1


def buffer(p, x, row, flow="west"):
    """A chest in a belt: belt | inserter | chest | inserter | belt on tiles x+2 .. x-2 (for
    west). The packs wait here until the labs take them. Returns the tile the belt goes on from."""
    s = -1 if flow == "west" else 1
    p.add(INS, x - s, row, drop=flow)
    p.add("iron-chest", x, row)
    p.add(FAST, x + s, row, drop=flow)
    p.add(POLE, x, row - 1)
    return x + 2 * s


def pipe_rules(p):
    """For pipes from the oil block: never surface on a lane column of the bus, and keep out
    of the bands south of ours (cross the bus in our own gap rows, come north at x = 60/61)."""
    avoid = {(x, y) for x in range(8, 111, 3) for y in range(-340, -140)}
    rows = TOP["yellow"] - 1      # the rows themselves (x < 7) are for machines: cross the bus first
    return avoid, (lambda t: 2.0 if t[1] > SOUTH + 1 and t[0] < 59 else 1.0 if t[0] < 7 and t[1] > rows else 0)


def riser(p, x, y_port, y_foot, fluid):
    """A pipe-to-ground pair from the tile in front of a machine's port to the header row."""
    oil._dive(p, x, y_port, y_foot, fluid)


def header(p, feet, row, fluid):
    """A line of pipe along `row` through the columns `feet` (east to west): a plain pipe on
    every foot (the risers end beside them), pipe-to-ground pairs between."""
    reach = p.UG
    for a, b in zip(feet, feet[1:]):
        x = a - 1
        while x > b:
            far = max(x - reach, b + 1)
            if far >= x:                                   # one tile left: a plain pipe
                p.lay_pipe((x, row), fluid)
            else:
                p.lay_pipe((x, row), fluid, "pipe-to-ground", "east")
                p.lay_pipe((far, row), fluid, "pipe-to-ground", "west")
                for k in range(far + 1, x):
                    p.dive[(k, row)].add("x")
            x = far - 1
    for x in feet:
        if p.pipe.get((x, row), ("",))[0] != fluid:
            p.lay_pipe((x, row), fluid)


# ---------------------------------------------------------------- stage 1

def lab_rows():
    """[(top row, west tile, number of labs)] of the old lab bands (factory plan), north first."""
    bands = {}
    for e in json.loads((PLANS / "factory.json").read_text(encoding="utf-8"))["entities"]:
        if e["item"] == LAB:
            bands.setdefault(round(e["y"] - 1.5) - 3, []).append(round(e["x"] - 1.5))
    return [(top, min(xs), len(xs)) for top, xs in sorted(bands.items())]


def purple_labs(p, yard):
    """Trunk x = TRUNK from the T (laid by purple-pack) south to the old labs' S2 belts."""
    labs = lab_rows()
    t_row = TOP["purple"] + 8
    split = labs[0][0] + 7                      # splitter one row above the north row's S2
    p.belt([(TRUNK, t_row + 1), (TRUNK, split - 1)])
    p.add("splitter", TRUNK, split, dir="south")
    skipped = []
    for k, (top, x, n) in enumerate(labs):
        s2 = top + 8
        for i in range(n):
            # (a lab whose pick-up tile on S2 is taken, e.g. by oil-west's pipe, is left out)
            if p._can(x + 3 * i + 1, s2):
                # (a piece of blue's old pack column under the inserter is taken away by the builder)
                p.add(LONG, x + 3 * i + 1, top + 6, drop="north", **over_stale(p, x + 3 * i + 1, top + 6))
                p.add(POLE, x + 3 * i + 2, top + 6, **over_stale(p, x + 3 * i + 2, top + 6))
            else:
                skipped.append((x + 3 * i, top))
        end = x + 3 * n - 2
        if k == 0:
            line(p, TRUNK + 1, end, s2)
        else:
            p.belt([(TRUNK, split + 1), (TRUNK, s2 - 1)], last="south")
            p.add("transport-belt", TRUNK, s2, dir="east")
            line(p, TRUNK + 1, end, s2)
    p.skipped = skipped


def purple_circuits(p, yard, grid):
    # --- band -221: circuits, cable inserted directly from both sides
    b = Band(p, TOP["ec"])
    y = b.y
    for _ in range(6):
        x = b.unit(11)
        b.machine(x, CABLE), b.machine(x + 4, EC), b.machine(x + 8, CABLE)
        b.pass_(x + 3, "east", FAST), b.pass_(x + 7, "west", FAST)
        b.take("N2", x + 1), b.take("N2", x + 9)
        b.take("N1", x + 5, FAST)
        b.give("S1", x + 5, FAST)
    yard.tap_w(CU, y, b.reach["N2"])
    yard.tap_w(FE, y + 1, b.reach["N1"])
    yard.east(y + 7, b.reach["S1"], EC_X - 1)
    yard.start(EC, EC_X, y + 7)
    grid = b.poles(grid)
    # --- band -233: advanced circuits, one cable machine between two
    p.phase += 1
    b = Band(p, TOP["ac"])
    y = b.y
    for _ in range(6):
        x = b.unit(11)
        b.machine(x, AC), b.machine(x + 4, CABLE), b.machine(x + 8, AC)
        b.pass_(x + 3, "west"), b.pass_(x + 7, "east")
        b.take("N2", x + 5)
        for ax in (x, x + 8):
            b.take("N1", ax), b.take("S2", ax + 1), b.give("S1", ax)
    ac_depot(p, x, y)
    # The pair lane advanced circuit | circuit starts on this band's product row.
    row = y + 7
    yard.east(row, b.reach["S1"], CE_X - 1)
    yard.extend(EC, row + 2)
    p.held.discard((EC_X, row + 1))
    p.add("splitter", EC_X - 1, row + 1, dir="north")
    yard.lanes[EC][1] = row
    p.belt([(EC_X - 1, row), (CE_X + 1, row)])
    yard.pair(AC + "|" + EC, CE_X, row)
    yard.tap_w(CU, y, b.reach["N2"])
    yard.tap_w(EC, y + 1, b.reach["N1"])
    yard.tap_w(PLASTIC, y + 8, b.reach["S2"])
    return b.poles(grid)


AC_DEPOT_FOR = ["rocket-smelt", "rocket-rows", "rocket-oil", "rocket-kit", "rocket-silo", "rocket-satellite"]


AC_STACK = 200                 # advanced circuits a stack holds (game data)


def ac_depot_bar(db, plans=AC_DEPOT_FOR):
    """Stacks the advanced-circuit depot holds: what the builders need for every entity of
    `plans` whose recipe takes advanced circuits (electric furnaces of rocket-smelt above all),
    read from the plans and the recipes - no fixed count. At least one stack."""
    per = {r: a for r, a in db.execute("select recipe, amount from ingredient where item = ?", (AC,))}
    need = 0
    for name in plans:
        path = PLANS / f"{name}.json"
        if path.exists():
            need += sum(per.get(e["item"], 0) for e in json.loads(path.read_text(encoding="utf-8"))["entities"])
    return max(1, math.ceil(need / AC_STACK))


def ac_depot(p, x, y):
    """Builders' advanced-circuit depot: a fast inserter takes from the westmost advanced
    circuit machine of band `y` (top-left x) into a barred chest west of the band; the
    machine's belt inserter takes the rest, and all of it once the chest is full. Without
    it no builder can make an electric furnace (rocket-smelt has 72): no depot held any
    advanced circuit or plastic."""
    p.add(FAST, x - 1, y + 4, drop="west")
    p.add("iron-chest", x - 2, y + 4, bar=ac_depot_bar(p.world.db))
    p.add(POLE, x - 1, y + 3)
    p.depots = [{"item": AC, "chest": [x - 1.5, y + 4.5], "stand": [x - 2.5, y + 4.5], "plan": p.name}]


def purple_pack(p, yard, grid):
    y = TOP["purple"]
    # --- pair lanes steel|brick and stone|iron, the stone lane
    # T rows: free rows of the bus beside bands -221 and -233. Taps on one lane must come
    # south to north across all plans: iron is tapped at -220 (circuits) before -228 here.
    sb, sf = TOP["ec"] + 2, TOP["ac"] + 5
    yard.tap_e(STEEL, sb, SB_X - 1)
    yard.tap_e(BRICK, sb + 1, SB_X + 2, last="north")
    yard.pair(STEEL + "|" + BRICK, SB_X, sb, loop=True)
    yard.tap_e(FE, sf, SF_X - 1)
    p.belt([(STONE_X, SOUTH), (STONE_X, sf + 1), (SF_X + 2, sf + 1)], last="north")   # the stone lane ends here
    yard.pair(FE + "|" + STONE, SF_X, sf, loop=True)
    p.phase += 1
    b = Band(p, y)
    # engines: gear > engine < pipe, twice; the engines go east on N1 to their lane
    for _ in range(2):
        x = b.unit(11)
        b.machine(x, "iron-gear-wheel"), b.machine(x + 4, "engine-unit"), b.machine(x + 8, "pipe")
        b.pass_(x + 3, "east"), b.pass_(x + 7, "west")
        b.take("S2", x + 1), b.take("S2", x + 9)
        b.take("S1", x + 4)
        b.give("N1", x + 5)
    engine_west = b.reach.pop("N1")
    # rails: rail < stick > rail
    x = b.unit(11, gap=1)
    b.machine(x, "rail"), b.machine(x + 4, "iron-stick"), b.machine(x + 8, "rail")
    b.pass_(x + 3, "west", FAST), b.pass_(x + 7, "east", FAST)
    b.take("S2", x + 5)
    for rx in (x, x + 8):
        b.take("S1", rx, FAST), b.take("S2", rx + 1), b.give("N1", rx + 1, FAST)
    rail_east, s2_west = x + 9, b.reach.pop("S2")
    # packs: electric furnace > pack < productivity module, three times
    b.unit(0, gap=1)
    pack_east = None
    for _ in range(3):
        x = b.unit(11)
        b.machine(x, "electric-furnace"), b.machine(x + 4, PURPLE), b.machine(x + 8, "productivity-module")
        b.pass_(x + 3, "east"), b.pass_(x + 7, "west")
        b.take("N2", x + 1), b.take("S1", x, FAST)
        b.take("N2", x + 9)
        b.take("N1", x + 5, FAST)
        b.give("S2", x + 5)
        pack_east = pack_east or x + 5
    yard.tap_w(AC + "|" + EC, y, b.reach["N2"])
    yard.tap_w(STEEL + "|" + BRICK, y + 7, b.reach["S1"])
    yard.tap_w(FE + "|" + STONE, y + 8, s2_west)
    yard.east(y + 1, engine_west, ENGINE_X - 1)
    yard.start("engine-unit", ENGINE_X, y + 1)
    p.belt([(rail_east, y + 1), (b.reach["N1"], y + 1)])
    # packs: west along S2, a buffer chest, on to the T of the trunk
    row = y + 8
    bx = b.west - 4
    p.belt([(pack_east, row), (bx + 2, row)])
    nxt = buffer(p, bx, row)
    p.belt([(nxt, row), (TRUNK, row)], last="south")
    grid = b.poles(grid)
    p.wire(b_pole(p, b), (bx, row - 1))
    return grid


def b_pole(p, b):
    """The westmost pole of a band."""
    poles = [(round(e["x"] - 0.5), round(e["y"] - 0.5)) for e in p.entities
             if e["item"] == POLE and b.y + 2 <= e["y"] <= b.y + 7 and e["x"] < ROW_EAST + 1]
    return min(poles)


def yellow_lds(p, yard, grid):
    b = Band(p, TOP["lds"])
    y = b.y
    for _ in range(7):
        x = b.unit(3)
        b.machine(x, "low-density-structure")
        b.take("N1", x, FAST), b.take("N2", x + 1), b.take("S2", x + 1), b.give("S1", x)
    row = y + 7
    yard.east(row, b.reach["S1"], LS_X - 1)
    yard.tap_e(STEEL, row + 1, LS_X + 2, last="north")     # before the tap further north on the same lane
    yard.tap_w(CU, y + 1, b.reach["N1"])
    yard.tap_w(STEEL, y, b.reach["N2"])
    yard.tap_w(PLASTIC, y + 8, b.reach["S2"])
    yard.pair("low-density-structure|" + STEEL, LS_X, row, loop=True)
    return b.poles(grid)


def yellow_chem(p, yard, grid):
    b = Band(p, TOP["chem"])
    y = b.y
    ax = b.unit(3)                        # sulfuric acid, turned south: water in from the south, acid out north
    b.machine(ax, "sulfuric-acid", CHEM, dir="south")
    b.take("N1", ax), b.take("N2", ax + 1)
    bx = b.unit(3, gap=1)                 # batteries, facing north: acid in from the north
    b.machine(bx, "battery", CHEM)
    b.take("N1", bx + 1), b.take("S1", bx), b.give("S2", bx + 1)
    yard.tap_w(SULFUR, y, b.reach["N2"])   # before the iron: its splitter stands on the iron branch's row
    yard.tap_w(FE, y + 1, b.reach["N1"])   # from lane 59, under every lane west of it
    yard.tap_w(CU, y + 7, b.reach["S1"])
    # batteries east on S2; the engine lane ends in the same T: pair lane battery | engine
    row = y + 8
    yard.east(row, b.reach["S2"], EB_X - 1)
    yard.turn_w("engine-unit", row, EB_X + 1)
    yard.pair("battery|engine-unit", EB_X, row)
    # fluids: acid header (plain pipes: the processing units join it from the north) in the
    # gap north of the band, water from the oil block
    p.phase += 1
    riser(p, ax + 2, y + 2, y - 1, "sulfuric-acid")
    riser(p, bx, y + 2, y - 1, "sulfuric-acid")
    p.line((bx, y - 2), (ax + 2, y - 2), "sulfuric-acid")
    riser(p, ax + 2, y + 6, y + 9, "water")
    p.phase -= 1
    grid = b.poles(grid)
    p.phase += 1
    avoid, penalty = pipe_rules(p)
    goals = p.network_goals("water", foreign="only", box=(40, -160, 90, -120))
    p.connect(((ax + 2, y + 10), None), goals, "water", avoid=avoid, margin=30, penalty=penalty)
    return grid


def yellow_pack(p, yard, grid):
    b = Band(p, TOP["yellow"])
    y = b.y
    lube, acid, pack_east = [], [], None
    for _ in range(3):
        x = b.unit(15)
        b.machine(x, "electric-engine-unit", dir="north")
        b.machine(x + 4, "flying-robot-frame")
        b.machine(x + 8, YELLOW)
        b.machine(x + 12, "processing-unit", dir="south")
        b.pass_(x + 3, "east"), b.pass_(x + 7, "east"), b.pass_(x + 11, "west")
        b.take("N1", x), b.take("N2", x + 2)                                  # circuits, engines
        b.take("N1", x + 4), b.take("N2", x + 5), b.take("S1", x + 4)         # circuits, batteries, steel
        b.take("S1", x + 8), b.give("S2", x + 9)                              # structure in, packs out
        b.take("N1", x + 12, FAST)                                            # 20 circuits + 2 red per unit
        lube.append(x + 1)
        acid.append(x + 13)
        pack_east = pack_east or x + 9
    yard.tap_w(AC + "|" + EC, y + 1, b.reach["N1"])
    yard.tap_w("battery|engine-unit", y, b.reach["N2"])
    yard.tap_w("low-density-structure|" + STEEL, y + 7, b.reach["S1"])
    row = y + 8
    bx = b.west - 4
    p.belt([(pack_east, row), (bx + 2, row)])
    nxt = buffer(p, bx, row)
    t_row = TOP["purple"] + 8
    p.belt([(nxt, row), (YELLOW_COL, row), (YELLOW_COL, t_row), (TRUNK - 1, t_row)])
    p.phase += 1
    for x in acid:
        riser(p, x, y + 6, y + 9, "sulfuric-acid")
    for x in lube:
        riser(p, x, y + 2, y - 1, "lubricant")
    p.phase -= 1
    grid = b.poles(grid)
    p.wire(b_pole(p, b), (bx, row - 1))
    p.phase += 1
    # The first foot stands on yellow-chem's acid header; the line goes on west from its end.
    west_end = min(t[0] for t, (f, item, _) in p.pipe.items() if f == "sulfuric-acid" and t[1] == y + 10 and item == "pipe")
    header(p, [west_end] + [x for x in acid if x < west_end], y + 10, "sulfuric-acid")
    header(p, lube, y - 2, "lubricant")
    avoid, penalty = pipe_rules(p)
    p.connect(((lube[0] + 1, y - 2), "west"), p.network_goals("lubricant", foreign="only"), "lubricant",
              avoid=avoid, margin=30, penalty=penalty)
    return grid


# ---------------------------------------------------------------- stage 2

def military(p, yard, grid):
    b = Band(p, TOP["military"])
    y = b.y
    # pair lanes, their T's in the free rows of the bus beside this band: iron|coal (the coal
    # lane x = 92 ends in it) and steel|copper
    fc, sc = y + 6, y + 3
    yard.tap_e(FE, fc, FC_X - 1)
    p.belt([(COAL_X, SOUTH), (COAL_X, fc), (FC_X + 1, fc)])
    yard.pair(FE + "|" + COAL, FC_X, fc)
    yard.tap_e(STEEL, sc, SC_X - 1)
    yard.tap_e(CU, sc + 1, SC_X + 2, last="north")
    yard.pair(STEEL + "|" + CU, SC_X, sc, loop=True)
    p.phase += 1
    # magazines > piercing rounds: steel and copper come in on N1, the rounds leave west on N1
    x = b.unit(7)
    b.machine(x, "piercing-rounds-magazine"), b.machine(x + 4, "firearm-magazine")
    b.pass_(x + 3, "west")
    b.take("N2", x + 5)
    b.take("N1", x + 2)
    n1_in = b.reach.pop("N1")
    b.give("N1", x)
    rounds_east = b.reach.pop("N1")
    b.unit(0, gap=1)
    pack_west = None
    for _ in range(4):
        x = b.unit(11)
        b.machine(x, "grenade"), b.machine(x + 4, MIL), b.machine(x + 8, "stone-wall")
        b.pass_(x + 3, "east"), b.pass_(x + 7, "west")
        b.take("N2", x + 1), b.take("S2", x + 9)
        b.take("N1", x + 4), b.give("S1", x + 4)
        pack_west = x + 4
    yard.tap_w(FE + "|" + COAL, y, b.reach["N2"])
    yard.tap_w(STEEL + "|" + CU, y + 1, n1_in)
    yard.tap_w(BRICK, y + 8, b.reach["S2"])
    p.belt([(rounds_east, y + 1), (b.reach["N1"], y + 1)])
    # packs east on S1 into the T with the space lane (x = 101, fed from the south by the rocket block)
    row = y + 7
    yard.east(row, pack_west, MS_X - 1)
    p.belt([(SPACE_X, SOUTH), (SPACE_X, row + 1), (SPACE_X, row), (MS_X + 1, row)])
    yard.pair(MIL + "|" + SPACE, MS_X, row)
    return b.poles(grid)


# ---------------------------------------------------------------- military packs now (mil-pack)
# Not a stage-2 plan: the survival research (bin/techplan military) needs military packs before
# the rocket. A plan of its own outside NAMES, so the stage 1 and 2 plans take its lanes as given:
# after building it, regenerate them with `bin/late all -q` (they continue the lanes from its taps).

MIL_RATE = 15                          # packs/min wanted (bin/techplan military: deadlines need ~6)
MIL_TOP = (BLUE_ROW - 7) - 9           # the band right above blue-pack's (top = its S1 - 7)
COAL_TAP = (55, -35)                   # coal-1's belt runs south on x = 54 here; the splitter's east half
MIL_DROP_X = -38                       # military packs fall onto blue-pack's belt here (its free north lane)


def mil_units(rate=MIL_RATE):
    """Pack units (grenade > pack < wall) for `rate` packs/min: a pack machine makes 2 packs in
    10 s / 0.75; a grenade machine one grenade (= 2 packs) in 8 s / 0.75."""
    per_unit = min(2 * 60 * 0.75 / 10, 2 * 60 * 0.75 / 8)
    return max(1, math.ceil(rate / per_unit))


def mil_pack(p, yard, grid):
    b = Band(p, MIL_TOP)
    y = b.y
    bus = {(x, yy) for x in BUS_COLUMNS for yy in range(y - 4, -20)}
    # coal: a splitter in coal-1's south-running belt, the east half north to the iron|coal T
    fc, sc = y + 6, y + 3
    p.add("splitter", COAL_TAP[0], COAL_TAP[1], dir="south", replace=True)
    p.route((COAL_TAP[0], COAL_TAP[1] + 1), (FC_X + 1, fc), last="west", avoid=bus)
    yard.tap_e(FE, fc, FC_X - 1)
    yard.pair(FE + "|" + COAL, FC_X, fc)
    yard.tap_e(STEEL, sc, SC_X - 1)
    yard.tap_e(CU, sc + 1, SC_X + 2, last="north")
    yard.pair(STEEL + "|" + CU, SC_X, sc, loop=True)
    p.phase += 1
    # magazines > piercing rounds (as military())
    x = b.unit(7)
    b.machine(x, "piercing-rounds-magazine"), b.machine(x + 4, "firearm-magazine")
    b.pass_(x + 3, "west")
    b.take("N2", x + 5)
    b.take("N1", x + 2)
    n1_in = b.reach.pop("N1")
    b.give("N1", x)
    rounds_east = b.reach.pop("N1")
    b.unit(0, gap=1)
    gives = []
    for _ in range(mil_units()):
        x = b.unit(11)
        b.machine(x, "grenade"), b.machine(x + 4, MIL), b.machine(x + 8, "stone-wall")
        b.pass_(x + 3, "east"), b.pass_(x + 7, "west")
        b.take("N2", x + 1), b.take("S2", x + 9)
        b.take("N1", x + 4), b.give("S1", x + 4)
        gives.append(x + 4)
    yard.tap_w(FE + "|" + COAL, y, b.reach["N2"])
    yard.tap_w(STEEL + "|" + CU, y + 1, n1_in)
    yard.tap_w(BRICK, y + 8, b.reach["S2"])
    p.belt([(rounds_east, y + 1), (b.reach["N1"], y + 1)])
    # packs west along S1, through a buffer chest (the stock techplan waits for), then south onto
    # the free (north) lane of blue-pack's belt, which runs west along BLUE_ROW to the labs
    row = y + 7
    end = min(gives) - 2
    p.belt([(max(gives), row), (end + 2, row)])
    on = buffer(p, end, row)
    p.route((on, row), (MIL_DROP_X, BLUE_ROW - 1), last="south")
    return b.poles(grid)


def column(p, col, y_from, rows, x_end):
    """A belt north along `col` from y_from, feeding each of `rows` (south to north) eastwards
    to x_end: a splitter under every row but the last, where the column turns."""
    at = y_from
    for k, row in enumerate(rows):
        last = k == len(rows) - 1
        stop = row if last else row + 2
        if at >= stop:
            p.route((col, at), (col, stop), last="east" if last else "north", straight=at > stop) if at > stop else \
                p.add("transport-belt", col, at, dir="east" if last else "north")
        if not last:
            p.add("splitter", col, row + 1, dir="north")
            at = row
        line(p, col + 1, x_end, row)


def labs(p, yard, grid):
    tops = [TOP["labs"] - 12 * k for k in range(LAB_BANDS)]
    # red|green: the two lanes are continued north and meet in a T between them (x = 30)
    rg = TOP["military"] - 2
    yard.extend(RED, rg + 1)
    p.held.discard((SOURCE[RED], rg))
    p.add("transport-belt", SOURCE[RED], rg, dir="east")
    del yard.lanes[RED]
    yard.turn_w(GREEN, rg, SOURCE[GREEN] - 1)
    yard.pair(RED + "|" + GREEN, SOURCE[RED] + 1, rg)
    p.held.difference_update((x, yy) for x in (SOURCE[RED], SOURCE[GREEN]) for yy in range(-340, rg))   # both lanes end here
    p.phase += 1
    # purple|yellow: a splitter under the trunk's T sends half west and north (column x = -74)
    t_row = TOP["purple"] + 8
    p.add("splitter", TRUNK - 1, t_row + 1, dir="south", replace=True)
    p.belt([(TRUNK - 1, t_row + 2), (BRANCH_COL + 1, t_row + 2)])
    column(p, BRANCH_COL, t_row + 2, [y + 8 for y in tops], ROW_EAST - 1)
    # blue: a splitter in blue-pack's pack belt sends half west and north (column x = -76)
    p.add("splitter", -20, BLUE_ROW - 1, dir="west", replace=True)
    p.route((-21, BLUE_ROW - 1), (BLUE_COL + 1, BLUE_ROW - 1), straight=True)
    column(p, BLUE_COL, BLUE_ROW - 1, tops, ROW_EAST - 1)
    for y in tops:
        p.phase += 1
        b = Band(p, y)
        for _ in range(LABS_PER_BAND):
            x = b.unit(3)
            b.machine(x, None, LAB)
            b.take("N1", x), b.take("N2", x + 1), b.take("S1", x), b.take("S2", x + 1)
        yard.tap_w(RED + "|" + GREEN, y + 1, b.reach["N1"])
        yard.tap_w(MIL + "|" + SPACE, y + 7, b.reach["S1"])
        grid = b.poles(grid)
    return grid


# ---------------------------------------------------------------- generate

BUILDERS = {"purple-labs": purple_labs, "purple-circuits": purple_circuits, "purple-pack": purple_pack,
            "yellow-lds": yellow_lds, "yellow-chem": yellow_chem, "yellow-pack": yellow_pack,
            "late2-military": military, "late2-labs": labs, "mil-pack": mil_pack}


def generate(names=NAMES, save=True):
    yard = Yard()
    plans, done = [], []
    grid = None
    for name in names:
        p = LatePlan(name, done)
        yard.use(p)
        if grid is None:
            grid = p.nearest_pole(6, SOUTH, built=False)
        if name == "purple-labs":
            purple_labs(p, yard)
        else:
            grid = BUILDERS[name](p, yard, grid)
        if p.problems:
            print(p.draw())
            raise SystemExit(f"{name}: cannot lay this out:\n  " + "\n  ".join(p.problems))
        if save:
            p.save(**({"depots": p.depots} if getattr(p, "depots", None) else {}))
        plans.append(p)
        done.append(name)
    return plans, yard


def check(names=None):
    """oil.check with oil-advanced as context (the stock checker leaves it out while the
    plans it replaces are there, and then our lubricant has no source)."""
    names = [n for n in (names or NAMES) if (PLANS / f"{n}.json").exists()]
    mine = oil.load(names)
    other = oil.load(context(*names))
    ents = [e for _, e in mine] + [e for _, e in other]
    own = range(len(mine))
    problems, seen = [], {}
    for n, e in enumerate(ents):
        for t in oil.footprint(e):
            if t in seen:
                m = seen[t]
                same = (ents[m]["item"] == e["item"] and len(oil.footprint(e)) == 1
                        and (ents[m].get("dir", "north"), ents[m].get("ug")) == (e.get("dir", "north"), e.get("ug")))
                same = same or e.get("replace") or ents[m].get("replace")
                if (n in own or m in own) and not same:
                    problems.append(f"overlap at {t}: {ents[m]['item']} and {e['item']}")
            else:
                seen[t] = n
    from .world import World
    anchors = oil.world_poles(World())
    for _, e in other:
        proto = oil.PROTOS.entity(e["item"])
        if proto and proto["type"] == "electric-pole":
            anchors.append((e["x"], e["y"], proto["wire"]))
    problems += oil.check_fluids(ents, own)[0]
    problems += oil.check_power(ents, own, anchors)
    print(f"check {', '.join(names)}: {len(mine)} entities, " + (f"{len(problems)} problems" if problems else "ok"))
    for q in problems:
        print("  " + q)
    return problems


def main():
    args = sys.argv[1:]
    if not args:
        for name in NAMES:
            print(f"{name:16} {DOC[name]}")
        return
    if args[0] == "check":
        sys.exit(1 if check(args[1:] or None) else 0)
    if args[0] == "needs":
        for name in NAMES:
            rows, load = oil.needs(name)
            missing = sorted({str(t) for _, t, ok in rows if not ok})
            print(f"{name:16} {load:5.0f} kW   needs: {', '.join(missing) or 'nothing (can be built now)'}")
        return
    if args[0] == "mil-pack":
        plans, _ = generate(["mil-pack"], save="--dry" not in args)
        for q in plans:
            if "-q" not in args:
                print(q.draw())
            print(PLANS / f"{q.name}.json", len(q.entities), "entities:", q.bill())
        sys.exit(1 if check(["mil-pack"]) else 0)
    if args[0] == "rates":
        return rates(float(args[1]) if len(args) > 1 else 19.3)
    want = {"all": NAMES, "stage1": STAGE1, "stage2": NAMES}.get(args[0], NAMES[:NAMES.index(args[0]) + 1] if args[0] in NAMES else None)
    if want is None:
        sys.exit(__doc__)
    show = NAMES if args[0] == "all" else STAGE1 if args[0] == "stage1" else STAGE2 if args[0] == "stage2" else [args[0]]
    plans, yard = generate(want)
    for p in plans:
        if p.name in show:
            if "-q" not in args:
                print(p.draw())
            print(PLANS / f"{p.name}.json", len(p.entities), "entities:", p.bill())
    print("lanes (x, next free row north):",
          ", ".join(f"{n} {x},{h}" for n, (x, h) in sorted(yard.lanes.items(), key=lambda kv: kv[1][0])))
    check([p.name for p in plans])


def rates(target):
    """Machines and flows for `target` packs a minute of each, from the recipes in world.db."""
    from .world import connect
    db = connect()
    rec = {n: (s, c) for n, s, c in db.execute("select name, seconds, category from recipe")}
    ing, out = {}, {}
    for r, i, a, f in db.execute("select recipe, item, amount, fluid from ingredient"):
        ing.setdefault(r, []).append((i, a))
    for r, i, a, f in db.execute("select recipe, item, amount, fluid from product"):
        out.setdefault(r, {})[i] = a
    made = [PURPLE, YELLOW, "rail", "iron-stick", "electric-furnace", "productivity-module", "processing-unit",
            "flying-robot-frame", "low-density-structure", "electric-engine-unit", "engine-unit", "iron-gear-wheel",
            "pipe", "battery", "sulfuric-acid", AC, EC, CABLE]
    need = {PURPLE: target, YELLOW: target}
    for item in made:
        crafts = need.get(item, 0) / out[item][item]
        for i, a in ing[item]:
            need[i] = need.get(i, 0) + crafts * a
    print(f"{target} packs/min of each: item, per minute, machines by crafting speed (assembler 2 = 0.75, chemical plant = 1)")
    for item in made:
        speed = 1 if rec[item][1] == "chemistry" else 0.75
        n = need[item] / out[item][item] * rec[item][0] / 60 / speed
        print(f"  {item:26} {need[item]:8.1f}   {n:5.2f}")
    print("from lanes and pipes:")
    for item in sorted(need):
        if item not in made:
            print(f"  {item:26} {need[item]:8.1f}")
