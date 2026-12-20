"""Science v2, stage 4: production (purple) and utility (yellow) packs for the science
cells' labs (docs/science-v2.md).

  bin/science2 numbers [purple|yellow] [SPM]   rows, machines, gates, lanes, power of a pack cell
  bin/science2 sites                           free places for each cell (BOXES), best first
  bin/science2 plans [-q] [--save]             plans/v2-purple-1.json, v2-yellow-1.json and
                                               v2-py-link-1a.json; with --save also the check
  bin/science2 check                           agent/oil.check of the three plans (overlaps,
                                               fluids, power), the replaced cells left out
  bin/science2 gates                           what each gate must bring, where

A science cell (agent/scale.py) makes red, green and blue and researches them in its own labs.
From stage 4 on every technology also wants purple and yellow, so those labs need them too.
A pack cell is the same kind of block as a science cell (one bus north from its gates, rows west
of the lanes, scale's CellBus), making one pack at cell_spm(): the most at which no lane carries
more than one yellow belt (purple 65/min: the cable lane; yellow 30/min: the copper of the
circuit feeders). One cell holding both packs would be 141 x 234 tiles: no charted ground of
that size is free, so purple and yellow are two cells. Each pack leaves north on its own lane;
the link plan meets the two head-on at a T beside v2-cell-1a's labs (purple on the west side of
one belt, yellow on the east) and splits that belt to the free fourth belt (S2) of each lab band
(long-handed inserters; the patch to agent/scale.py in docs/science-v2.md). More pack cells
(the path to 105/min per science cell) join the same two routes.

Two yellow rows take a fluid (processing units: sulfuric acid; electric engines: lubricant).
Their machines get it through a pipe-to-ground pair from the port in front of each machine
under the row's two north belts to a header in the free rows north of the band; each header
comes from its own fluid gate at the south edge by a pipe column west of all rows. Batteries
come in on a gate belt that carries steel on its other side (the robot-frame row has four
inputs and a row has four belts).
"""
import json
import math
import sys

from . import scale
from .scale import (FE, CU, GEAR, CABLE, CHIP, STEEL, PLASTIC, PIPE, ENGINE, RCHIP, LAB_ROW, split)

PURPLE, YELLOW = "production-science-pack", "utility-science-pack"
STICK, RAIL, FURNACE, MODULE = "iron-stick", "rail", "electric-furnace", "productivity-module"
LDS, PU, EE, FRAME, BATTERY = "low-density-structure", "processing-unit", "electric-engine-unit", "flying-robot-frame", "battery"
STONE, BRICK, ACID, LUBE = "stone", "stone-brick", "sulfuric-acid", "lubricant"
FE_A = FE + "@a"
CU_A, CU_B = CU + "@a", CU + "@b"
BAT_STEEL = BATTERY + "|" + STEEL       # one gate belt: batteries on its west side, steel on its east side
PY = PURPLE + "|" + YELLOW             # the belt into the labs: purple west side, yellow east side
FLUIDS = [ACID, LUBE]

# One template per pack. `raw` = belt gates west to east (rule of Bus taps: a row's N1 lane
# stands west of its N2 lane); `rows` south to north: (recipe, inputs {belt: lane key}, options).
# Options: as Bus.row, plus
#   share  this row makes that part of the recipe's crafts (the rest: rows with merge=True)
#   merge  the product joins the lane an earlier row of the recipe started
#   fluid  the machines take this fluid at their north port (risers, header, column)
# `row_max` = machines a row (longer rows come in parts on one lane: narrower, one band taller).
TEMPLATES = {
    "purple": {"pack": PURPLE, "name": "v2-purple-1", "row_max": 12,
               "raw": [FE, CU_A, CU_B, STONE, STEEL, BRICK, PLASTIC],
               "rows": [
                   (STICK, {"N1": FE}, {}),
                   (RAIL, {"N1": STONE, "N2": STEEL, "S2": STICK}, {}),
                   (CABLE, {"N1": CU_A}, {"double": ("S1",)}),
                   (CHIP, {"S1": FE}, {"feeder": {"recipe": CABLE, "inputs": {"N1": CU_B}}}),
                   (RCHIP, {"N1": PLASTIC, "N2": CABLE, "S2": CHIP}, {}),
                   (FURNACE, {"N1": STEEL, "N2": BRICK, "S2": RCHIP}, {}),
                   (MODULE, {"N1": CHIP, "S2": RCHIP}, {}),
                   (PURPLE, {"N1": RAIL, "N2": FURNACE, "S2": MODULE}, {})]},
    "yellow": {"pack": YELLOW, "name": "v2-yellow-1", "row_max": 12,
               "raw": [FE, CU_A, CU_B, STEEL, PLASTIC, BAT_STEEL],
               "rows": [
                   (GEAR, {"N1": FE}, {}),
                   (PIPE, {"N1": FE}, {}),
                   (ENGINE, {"N1": STEEL, "N2": GEAR, "S2": PIPE}, {}),
                   (CABLE, {"N1": CU_A}, {"double": ("S1",)}),
                   (CHIP, {"S1": FE}, {"feeder": {"recipe": CABLE, "inputs": {"N1": CU_B}}}),
                   (RCHIP, {"N1": PLASTIC, "N2": CABLE, "S2": CHIP}, {}),
                   (LDS, {"N1": CU_A, "N2": STEEL, "S2": PLASTIC}, {}),
                   (PU, {"N1": CHIP, "S2": RCHIP}, {"fluid": ACID}),
                   (EE, {"N1": CHIP, "S2": ENGINE}, {"fluid": LUBE}),
                   (FRAME, {"N1": CHIP, "N2": EE, "S2": BAT_STEEL}, {}),
                   (YELLOW, {"N1": PU, "N2": FRAME, "S2": LDS}, {})]},
}
GATE_ROWS = 12          # rows between the gates and the first band (scale uses 15; 12 = a band, room for the S2 taps)
PTG_SPAN = 9            # tiles between the two ends of a pipe-to-ground pair in a column (the game allows 10)
LINK = "v2-py-link-1a"
SCIENCE_CELL = "v2-cell-1a"   # whose labs the packs go to
REPLACES = ("v2-cell-1c", "v2-cell-1b")   # held, unbuilt: the PY cells take their ground


def keep(*free):
    """Plans whose ground a plan of ours keeps off: every plan but `free` (its own, the replaced
    cells, plans that are to move)."""
    from .layout import PLANS
    drop = {*free, *REPLACES}
    return [f.stem for f in PLANS.glob("*.json") if f.stem not in drop]


def items_of(key):
    """The items a lane key carries: "copper-plate@b" -> ["copper-plate"], "a|b" -> ["a", "b"]."""
    return key.split("@")[0].split("|")


def level_now(d):
    return scale.level_now(d)


def design(d, kind, spm=None, level=None, check=True):
    """The rows of one pack cell (`kind` = "purple" or "yellow") at `spm` packs a minute (default
    cell_spm): machines per row exact for their inserters (agent/ratio.per_machine), the load of
    every lane, what each gate (belts and fluids) must bring, power."""
    from . import ratio
    t = TEMPLATES[kind]
    level = level or level_now(d)
    spm = spm or cell_spm(d, kind, level)
    g = scale._game(level)
    crafts, raw = scale.expand(d, {t["pack"]: spm / 60}, level, scale.HANDOVER)
    cap_belt = g.belt * 60
    total = dict(crafts)
    for recipe, _, opt in t["rows"]:      # feeders make what their row eats: that cable needs no row of its own
        fd = opt.get("feeder")
        if fd:
            crafts[fd["recipe"]] -= (total.get(recipe, 0) * opt.get("share", 1) * d.recipes[recipe]["in"][fd["recipe"]]
                                     / d.recipes[fd["recipe"]]["out"][fd["recipe"]])
    rows, lanes, problems, made, watts, fluids = [], {}, [], {}, 0.0, {}
    for recipe, inputs, opt in t["rows"]:
        per, out_n = d.recipes[recipe]["in"], d.recipes[recipe]["out"][recipe]
        want = crafts.get(recipe, 0) * 60 * opt.get("share", 1)
        fd = opt.get("feeder")
        eaten = want * per[fd["recipe"]] / d.recipes[fd["recipe"]]["out"][fd["recipe"]] if fd else 0
        kw = {"double": opt.get("double", ())}
        if fd:
            kw["feeder"] = {**fd, "inputs": {s: items_of(k)[0] for s, k in fd["inputs"].items()}}
        cap, why = ratio.per_machine(g, recipe, level["assembler"], {s: items_of(k)[0] for s, k in inputs.items()},
                                     near=level["near"], **kw)
        n = math.ceil(want / (cap * 60) - 1e-9)
        use = {}
        for k in inputs.values():
            use[k] = use.get(k, 0) + sum(want * per.get(i, 0) for i in items_of(k))
            for i in items_of(k):
                if i not in per:
                    problems.append(f"{kind} {spm:g}: row {recipe} takes lane {k}, the recipe has no {i}")
        if fd:
            for k in fd["inputs"].values():
                use[k] = use.get(k, 0) + eaten * d.recipes[fd["recipe"]]["in"][items_of(k)[0]]
        for k, v in use.items():
            lanes[k] = lanes.get(k, 0) + v
            if check and v > cap_belt + 1e-6:
                problems.append(f"{kind} {spm:g}: the {recipe} row takes {v:.0f} {k}/min from one branch belt ({cap_belt:.0f})")
        if opt.get("fluid"):
            fluids[opt["fluid"]] = fluids.get(opt["fluid"], 0) + want * per[opt["fluid"]]
        made[recipe] = made.get(recipe, 0) + want * out_n
        m = d.machines[level["assembler"]]
        watts += n * (2 if fd else 1) * (m["watts"] + m.get("drain", 0))
        rows.append({"recipe": recipe, "n": n, "parts": split(n, t["row_max"]), "inputs": inputs, "opt": opt,
                     "crafts": want, "cap": cap * 60, "why": why, "makes": want * out_n,
                     "load": want / (n * cap * 60) if n else 0})
    for k, v in lanes.items():
        if check and v > cap_belt + 1e-6:
            problems.append(f"{kind} {spm:g}: lane {k} carries {v:.0f}/min, a {scale.BLOCK_BELT} takes {cap_belt:.0f}")
        if k in made and abs(made[k] - v) > 1e-6 * max(1, v):
            problems.append(f"{kind} {spm:g}: {k} made {made[k]:.1f}/min, used {v:.1f}/min")
    gates = {k: lanes.get(k, 0) for k in t["raw"]}
    for item, v in raw.items():
        if item in FLUIDS:
            got = fluids.get(item, 0)
        else:
            got = sum(_item_load(d, rows, k, item) for k in t["raw"] if item in items_of(k))
        if abs(got - v * 60) > 1e-6 * max(1, v * 60):
            problems.append(f"{kind} {spm:g}: the recipe tree wants {v * 60:.1f} {item}/min, the gates bring {got:.1f}")
    machines = sum(r["n"] * (2 if r["opt"].get("feeder") else 1) for r in rows)
    return {"kind": kind, "pack": t["pack"], "spm": spm, "rows": rows, "gates": gates, "lanes": lanes, "fluids": fluids,
            "problems": problems, "machines": machines, "watts": watts, "raw": {k: v * 60 for k, v in raw.items()}}


def _item_load(d, rows, key, item):
    """Per minute of `item` the rows take from lane `key` (a mixed lane carries several items)."""
    out = 0.0
    for r in rows:
        per = d.recipes[r["recipe"]]["in"]
        if key in r["inputs"].values():
            out += r["crafts"] * per.get(item, 0)
        fd = r["opt"].get("feeder")
        if fd and key in fd["inputs"].values():
            eaten = r["crafts"] * per[fd["recipe"]] / d.recipes[fd["recipe"]]["out"][fd["recipe"]]
            out += eaten * d.recipes[fd["recipe"]]["in"].get(item, 0)
    return out


def cell_spm(d, kind, level=None):
    """The most packs a minute (a multiple of 5) at which no lane of the cell carries more than
    one belt: the size of the cell (purple 70, yellow 30 today)."""
    level = level or level_now(d)
    unit = design(d, kind, 60, level, check=False)
    worst = max(v / 60 for v in unit["lanes"].values())
    return 5 * math.floor(scale._game(level).belt * 60 / worst / 5)


def gate_items(d, des):
    """{gate key: {item: per minute}} (a mixed gate lists both of its items)."""
    return {k: {i: round(_item_load(d, des["rows"], k, i), 1) for i in items_of(k)} for k in TEMPLATES[des["kind"]]["raw"]}


# ---------------------------------------------------------------- the plan

def _column(p, x, y_from, y_to, fluid):
    """A fluid column north from the gate tile (x, y_from) to (x, y_to): a plain pipe on the gate
    tile, pipe-to-ground pairs PTG_SPAN apart (walkable), plain pipes for the rest."""
    p.lay_pipe((x, y_from), fluid)
    y = y_from - 1
    while y - PTG_SPAN > y_to:
        p.lay_pipe((x, y), fluid, "pipe-to-ground", "south")           # normal side south, goes under north
        p.lay_pipe((x, y - PTG_SPAN), fluid, "pipe-to-ground", "north")
        y -= PTG_SPAN + 1
    while y >= y_to:
        p.lay_pipe((x, y), fluid)
        y -= 1


def _fluid_row(p, row_x, n, top, fluid, column_x, gate_y):
    """Risers from each machine's north port (row_x + 3 i + 1, top + 2) under the row's north
    belts to (.., top - 1), a header along top - 2 from the column to the last riser, the column."""
    header = top - 2
    for i in range(n):
        x = row_x + 3 * i + 1
        p.held.discard((x, top + 2))
        p.lay_pipe((x, top + 2), fluid, "pipe-to-ground", "south")
        p.lay_pipe((x, top - 1), fluid, "pipe-to-ground", "north")
    _column(p, column_x, gate_y, header + 1, fluid)
    p.line((column_x, header), (row_x + 3 * (n - 1) + 1, header), fluid)


def pack_cell(kind, x0, gate_y, d, name=None, spm=None, level=None, reserve=None, save=True, world=None, power=True):
    """One pack cell as a plan: x0 = column of its first (westmost) belt gate, gate_y = the row of
    the gate tiles (north-facing belts); rows west of the lanes, fluid gates west of the rows.
    The pack leaves north on its own lane. Returns (plan, info)."""
    from .oil import FluidPlan
    t = TEMPLATES[kind]
    name = name or t["name"]
    level = level or level_now(d)
    des = design(d, kind, spm, level)
    spm = des["spm"]
    kw = {"world": world} if world else {}
    p = FluidPlan(name, "", reserve=keep(name, *MOVABLE.get(kind, ())) if reserve is None else reserve, **kw)
    p.problems += des["problems"]
    bus = scale._cell_bus()(p, x0, top=gate_y - GATE_ROWS, row_east=x0 - 4)
    gates = {k: bus.lane(k, gate_y) for k in t["raw"]}
    fluid_rows, started = [], set()
    for r in des["rows"]:
        opt = {k: v for k, v in r["opt"].items() if k in ("double", "feeder")}
        for k, n in enumerate(r["parts"]):
            bus.merge = k > 0 or bool(r["opt"].get("merge") and r["recipe"] in started)
            top = bus.row(r["recipe"], n, r["inputs"], r["recipe"], level["assembler"], stock=0, near=level["near"], **opt)
            if r["opt"].get("fluid"):
                fluid_rows.append((r["opt"]["fluid"], bus.row_east - 3 * n + 1, n, top))
        started.add(r["recipe"])
    bus.merge = False
    bus.finish(priority=False)
    # Fluids: the westmost column feeds the northmost fluid row, so no header crosses a column.
    west = min(x for x, _ in p.tiles)
    fluid_rows.sort(key=lambda f: f[3])                     # north first
    fluid_gates = {}
    for k, (fluid, rx, n, top) in enumerate(fluid_rows):
        cx = west - 3 - 2 * (len(fluid_rows) - 1 - k)
        fluid_gates.setdefault(fluid, [cx, gate_y])
        _fluid_row(p, rx, n, top, fluid, cx, gate_y)
    # The pack lane goes on two tiles north of everything: the link starts there.
    px, head = bus.lanes[t["pack"]]
    yt = min(y for _, y in p.tiles) - 1
    bus.extend(t["pack"], yt)
    exit_tile = [px, yt - 1]
    if power:
        scale.hook_power(p)
    xs, ys = [c[0] for c in p.tiles], [c[1] for c in p.tiles]
    gi = gate_items(d, des)
    info = {"name": name, "kind": kind, "pack": t["pack"], "spm": spm, "x0": x0, "gate_y": gate_y,
            "gates": {k: {"items": gi[k], "at": [x, gate_y], "dir": "north", "per_min": round(des["gates"][k], 1)}
                      for k, x in gates.items()},
            "fluid_gates": {f: {"at": at, "per_min": round(des["fluids"][f], 1)} for f, at in fluid_gates.items()},
            "exit": exit_tile, "box": [min(xs), min(ys), max(xs) + 1, max(ys) + 1], "machines": des["machines"],
            "mw": round(des["watts"] / 1e6, 1), "rows": [(r["recipe"], r["parts"], round(r["load"], 3)) for r in des["rows"]],
            "to": SCIENCE_CELL}
    p.description = (f"v2 {kind} cell: {t['pack']} {spm:g}/min, {des['machines']} {level['assembler']} ("
                     + ", ".join(f"{r['recipe']} {'+'.join(map(str, r['parts']))}"
                                 + (f" (+{r['n']} {r['opt']['feeder']['recipe']} feeding)" if r["opt"].get("feeder") else "")
                                 for r in des["rows"])
                     + "). Gates (north-facing belts): "
                     + ", ".join(f"{'|'.join(v['items'])} {v['per_min']:g}/min at ({v['at'][0]},{v['at'][1]})" for v in info["gates"].values())
                     + ("; fluids (pipe from the south): "
                        + ", ".join(f"{f} {v['per_min']:g}/min at ({v['at'][0]},{v['at'][1]})" for f, v in info["fluid_gates"].items())
                        if fluid_gates else "")
                     + f". The packs leave north at ({exit_tile[0]},{exit_tile[1]}) for {SCIENCE_CELL}'s labs ({LINK}). "
                     "agent/science2.py (bin/science2)")
    p.tiers = False
    if save:
        p.save(x={"kind": f"{kind}-cell", **info})
    return p, info


# ---------------------------------------------------------------- packs into the science cell's labs

def lab_inlets(cell=SCIENCE_CELL):
    """[(x, y)] north first: the tile west of each lab band's S2 belt of a saved science cell,
    where a west-fed S2 belt (the scale patch) takes its packs. Read from the plan's labs."""
    from .layout import PLANS
    p = json.loads((PLANS / f"{cell}.json").read_text(encoding="utf-8"))
    bands = {}
    for e in p["entities"]:
        if e["item"] == "lab":
            bands.setdefault(e["y"], []).append(e["x"])
    out = []
    for y, xs in sorted(bands.items()):
        top = int(y - 4.5)              # machine_row: machines at top + 3 .. top + 5, S2 = top + 8
        out.append((int(min(xs) - 1.5) - 1, top + 8))
    return out


def link(exits, inlets, name=LINK, column=None, reserve=None, save=True, world=None):
    """Belts from the pack cells' exits to every lab band's S2 inlet. The purple and the yellow
    belt meet head-on at a T on `column` (default two tiles west of the westmost inlet), three
    rows north of the northmost inlet: purple side-loads from the west, yellow from the east, so
    the belt south carries one on each side. Down the column a south-facing splitter at each
    inlet but the last sends its east output to that band; the last band takes the rest. A full
    band backs its branch up and its splitter gives everything to the others.
    `exits` = {"purple": tile, "yellow": tile}: the first belt of each route goes there."""
    from .layout import Plan
    kw = {"world": world} if world else {}
    p = Plan(name, "", reserve=keep(name, *[m for k in MOVABLE for m in MOVABLE[k]]) if reserve is None else reserve, **kw)
    inlets = sorted(inlets, key=lambda t: t[1])
    cx = column if column is not None else min(x for x, _ in inlets) - 2
    yt = inlets[0][1] - 2
    # the T and the column down to the bands first; the two routes then find their way round them
    p.held.add((cx, yt - 1))                                   # nothing may feed the T from behind
    p.add("transport-belt", cx, yt, dir="south")              # the T
    y = yt + 1
    for k, (ix, iy) in enumerate(inlets):
        last = k == len(inlets) - 1
        stop = iy if last else iy - 1
        if stop > y:
            p.belt([(cx, y), (cx, stop - 1)], last="south")
        if last:
            p.add("transport-belt", cx, iy, dir="east")
            if ix > cx:
                p.belt([(cx + 1, iy), (ix, iy)], last="east")
            break
        p.add("splitter", cx, iy - 1, dir="south")             # on (cx, iy-1) and (cx+1, iy-1)
        p.add("transport-belt", cx + 1, iy, dir="east")
        if ix > cx + 1:
            p.belt([(cx + 2, iy), (ix, iy)], last="east")
        p.add("transport-belt", cx, iy, dir="south")
        y = iy + 1
    p.route(tuple(exits["purple"]), (cx - 1, yt), last="east")
    p.route(tuple(exits["yellow"]), (cx + 1, yt), last="west")
    p.held.discard((cx, yt - 1))
    xs, ys = [c[0] for c in p.tiles], [c[1] for c in p.tiles]
    p.description = (f"v2 PY link: purple from {exits['purple']} and yellow from {exits['yellow']} meet at a T "
                     f"({cx},{yt}), one on each side of the belt, and go to each of {SCIENCE_CELL}'s lab bands' S2 belt "
                     f"(inlets {inlets}, a splitter each). agent/science2.py")
    p.tiers = False
    if save:
        p.save(x={"kind": "py-link", "exits": exits, "to": SCIENCE_CELL, "inlets": inlets, "t": [cx, yt],
                  "box": [min(xs), min(ys), max(xs) + 1, max(ys) + 1]})
    return p


# ---------------------------------------------------------------- where

class _FreeWorld:
    solid, wild, water, ore = {}, set(), set(), {}

    def buildable(self, x, y):
        return True


def extent(d, kind, level=None):
    """(west, north, east) of a pack cell relative to (x0, gate_y), from a dry run."""
    level = level or level_now(d)
    p, info = pack_cell(kind, 0, 0, d, name=f"v2-{kind}-probe", level=level, reserve=[], save=False,
                        world=_FreeWorld(), power=False)
    x1, y1, x2, y2 = info["box"]
    return -x1, -y1, x2


def _plan_tiles(name):
    from .layout import PLANS, Plan
    probe = Plan.__new__(Plan)
    path = PLANS / f"{name}.json"
    if not path.exists():
        return set()
    return {t for e in json.loads(path.read_text(encoding="utf-8"))["entities"] for t in probe.footprint(e)}


def feed_rows(kind):
    """Rows south of the gates kept free for the trunks: one per belt gate, and one more."""
    return len(TEMPLATES[kind]["raw"]) + 1


def sites(d, kind, box, world=None, level=None, margin=2, taken=(), movable=()):
    """Free places (x0, gate_y) for a pack cell in `box` (x1, y1, x2, y2): its body, feed rows and
    `margin` tiles round them on free ground (scale.ground; the replaced cells' ground counts as
    free; `taken` = boxes of cells placed meanwhile). Best = nearest the labs' first inlet."""
    from .world import World
    world = world or World()
    level = level or level_now(d)
    w, n, e = extent(d, kind, level)
    ix, iy = lab_inlets()[0]
    skip = (*REPLACES, *[TEMPLATES[k]["name"] for k in TEMPLATES], LINK, *movable)
    bad = set(scale.ground(world, box, skip=skip))
    for name in movable:            # what stands of a plan that is to move does not count either
        bad -= _plan_tiles(name)
    for b in taken:
        bad.update((x, y) for x in range(b[0], b[2]) for y in range(b[1], b[3]))
    x1, y1, x2, y2 = box
    W, H = x2 - x1, y2 - y1
    S = [[0] * (W + 1) for _ in range(H + 1)]
    for j in range(H):
        row, above, acc = S[j + 1], S[j], 0
        for i in range(W):
            acc += (x1 + i, y1 + j) in bad
            row[i + 1] = above[i + 1] + acc

    def free(ax, ay, bx, by):
        ax, ay, bx, by = ax - x1, ay - y1, bx - x1, by - y1
        if ax < 0 or ay < 0 or bx > W or by > H:
            return False
        return S[by][bx] - S[ay][bx] - S[by][ax] + S[ay][ax] == 0
    out = []
    fr = feed_rows(kind)
    for gy in range(y1 + n + margin, y2 - fr - margin):
        for x0 in range(x1 + w + margin, x2 - e - margin):
            if free(x0 - w - margin, gy - n - margin, x0 + e + margin, gy + 1 + fr + margin):
                out.append((abs(x0 - ix) + abs(gy - n - iy), (x0, gy)))
    out.sort()
    return [c for _, c in out]


# Where the cells go (bin/science2 sites). No other free ground of their size is charted
# (2026-12-20: a 160 x 256 block nowhere within 1,400 tiles; 87 x 155 nowhere but these two).
#   purple: the ground west of v2-cell-1a's labs that the held v2-cell-1c had (nothing moves)
#   yellow: the held v2-cell-1b's ground west of oil-f-m166-m1380's pipeline, beside oil-block-1
#           (acid, lubricant). power2-line-wsw's five big poles stand on it; the box test counts
#           them free (MOVABLE) because the saved cell's rows leave their tiles free (oil.check
#           and bin/build check: no overlap). Nothing has to move.
BOXES = {"purple": (-150, 90, 19, 300), "yellow": (-300, -160, -100, 75)}
MOVABLE = {"purple": (), "yellow": ("power2-line-wsw",)}


def place(d, kind, world=None):
    """(x0, gate_y) of a cell: the saved plan's, else the best site in BOXES[kind]."""
    at = scale.placed(TEMPLATES[kind]["name"])
    if at:
        return at
    got = sites(d, kind, BOXES[kind], world=world, movable=MOVABLE[kind])
    if not got:
        raise SystemExit(f"no free place for the {kind} cell in {BOXES[kind]}")
    return got[0]


# ---------------------------------------------------------------- reports

def print_numbers(d, kind, spm=None):
    level = level_now(d)
    des = design(d, kind, spm, level)
    print(f"{kind} cell at {des['spm']:g}/min ({level['label']})")
    print(f"  {des['machines']} {level['assembler']}, {des['watts'] / 1e6:.1f} MW (machines; inserters extra)")
    for r in des["rows"]:
        extra = f" +{r['n']} {r['opt']['feeder']['recipe']} feeding" if r["opt"].get("feeder") else ""
        fl = f", {r['opt']['fluid']}" if r["opt"].get("fluid") else ""
        print(f"  {r['recipe']:24} {'+'.join(map(str, r['parts'])):7}{extra:22} makes {r['makes']:7.1f}/min  "
              f"load {r['load']:.2f}  ({r['why']}{fl})")
    print("  gates (per minute):")
    gi = gate_items(d, des)
    for k in TEMPLATES[kind]["raw"]:
        print(f"    {k:28} {des['gates'][k]:7.1f}   " + ", ".join(f"{i} {v:g}" for i, v in gi[k].items()))
    for f, v in des["fluids"].items():
        print(f"    {f:28} {v:7.1f}   (pipe)")
    print("  lanes over 80% of a belt: " + (", ".join(f"{k} {v:.0f}" for k, v in des["lanes"].items() if v > 720) or "none"))
    print("  handover totals: " + ", ".join(f"{k} {v:.1f}" for k, v in sorted(des["raw"].items())))
    for x in des["problems"]:
        print("  PROBLEM", x)
    return des


def print_gates():
    from .layout import PLANS
    for kind, t in TEMPLATES.items():
        path = PLANS / f"{t['name']}.json"
        if not path.exists():
            print(f"{t['name']}: not saved")
            continue
        x = json.loads(path.read_text(encoding="utf-8"))["x"]
        print(f"{t['name']}: {x['pack']} {x['spm']}/min; gates (north-facing belts) at y {x['gate_y']}")
        for v in x["gates"].values():
            print(f"  ({v['at'][0]},{v['at'][1]})  {' | '.join(f'{i} {a:g}' for i, a in v['items'].items())}  /min")
        for f, v in x["fluid_gates"].items():
            print(f"  ({v['at'][0]},{v['at'][1]})  {f} {v['per_min']:g}/min (pipe from the south)")
        print(f"  exit {x['exit']} -> {LINK} -> {x['to']}")


NAMES = [TEMPLATES["purple"]["name"], TEMPLATES["yellow"]["name"], LINK]


def check(names=NAMES):
    """agent/oil.check of our plans against every other plan but the replaced cells and the plans
    that are to move (they must be retired / moved before ours are built)."""
    from . import oil
    return oil.check(list(names), exclude=[*REPLACES, *[m for k in MOVABLE for m in MOVABLE[k]]])


def generate(d, save=False, quiet=False):
    """Both pack cells and the link. Returns {name: plan}."""
    from .world import World
    world = World()
    out, exits = {}, {}
    for kind in ("purple", "yellow"):
        at = place(d, kind, world)
        p, info = pack_cell(kind, at[0], at[1], d, save=save, world=world)
        out[p.name], exits[kind] = p, info["exit"]
        if not quiet:
            print(p.description)
            print(f"  box {info['box']}, {len(p.entities)} entities, {info['mw']} MW machines")
        for x in p.problems:
            print(f"  PROBLEM {p.name}: {x}")
    lp = link(exits, lab_inlets(), save=save, world=world)
    out[lp.name] = lp
    if not quiet:
        print(lp.description)
        print(f"  {len(lp.entities)} entities")
    for x in lp.problems:
        print(f"  PROBLEM {lp.name}: {x}")
    return out


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else "help"
    d = scale.Data()
    if cmd == "numbers":
        kinds = [a for a in argv[1:] if a in TEMPLATES] or list(TEMPLATES)
        nums = [float(a) for a in argv[1:] if a.replace(".", "", 1).isdigit()]
        for kind in kinds:
            print_numbers(d, kind, nums[0] if nums else None)
    elif cmd == "sites":
        for kind in TEMPLATES:
            print(kind, extent(d, kind), sites(d, kind, BOXES[kind], movable=MOVABLE[kind])[:5])
    elif cmd == "plans":
        generate(d, save="--save" in argv, quiet="-q" in argv)
        if "--save" in argv:
            sys.exit(0 if check() else 1)
    elif cmd == "check":
        sys.exit(0 if check() else 1)
    elif cmd == "gates":
        print_gates()
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
