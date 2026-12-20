"""The refinery unit that tiles: one unit makes the oil products of one science cell and stands
beside the cell's gates, its product belts (and pipes) ending on the cell's gate tiles
(docs/oil2.md "The refinery unit", docs/science-v2.md "製油所ユニット").

  bin/oil2 block                     the units' numbers, the cells they serve and the interface lines
  bin/oil2 block N [N2 ...] [--save] [-q]
  bin/oil2 block N --gates [--save]  unit N's two product lines only (from its saved full plan): the
                                     cell's plastic and sulfur gates are fed by trunks from the main
                                     block (agent/cellfeed.py) until the unit has crude and coal
                                     generate unit N (plans/oil-block-N.json) for UNITS[N]; print, check

A unit has a kind (KINDS) after the cell it serves:

  blue    (v2-cell-1a, agent/scale.py): plastic and sulfur on belts into the cell's plastic and sulfur
          gates (px, gy), (px+3, gy). The cell is a saved plan of agent/scale.py with x.gates
          (runtime/scale-gates.json); its west column is U = sx+2, its rows gy+3..gy+27.
  purple  (v2-purple-1, agent/science2.py): plastic only, 4 plants (433/min at 65 packs/min) on one belt
          into the cell's plastic gate. No sulfur plant.
  yellow  (v2-yellow-1, agent/science2.py): plastic into the plastic gate; and an annex beside the cell's
          gates (ANNEX): sulfuric acid (1 plant, sulfur from the unit's sulfur plant by belt), 2 battery
          plants onto the battery|steel gate belt (batteries on its west lane, steel on its east lane by
          the steel feed of agent/pyfeed.py, side-loaded), a lubricant plant on the unit's heavy oil; acid
          and lubricant by pipe to the cell's fluid gates. Iron|copper come in at the annex's input gate.

A purple or yellow unit keeps its refinery rows where the unit of the retired cell stood (ANCHOR): the
field trunk of agent/oil_fields.py (oil-f-*) ends on that crude header, so it stays valid.

The unit keeps off the cell's box and the plate lane columns south of the gates (the plates come up
from the south there). It lays:

  plastic: up column U (purple: U-2), to the plastic gate (blue: west along row gy+2)
  sulfur:  (blue) up column U+1, west along row gy+1, north into the sulfur gate (sx, gy)
  coal:    the coal gate (U+1, gy+24) north-facing (purple: U-1): coal for the plastic plants
  crude:   a header on row gy+24; units of one row (same gy, within LINK tiles) share it (a pipe links
           unit N to the unit west of it); the field trunks of agent/oil_fields.py end on it
  water:   the first unit of a row has an offshore pump on the nearest shore; the others link to it

Sizing (recipes from the game, advanced processing, all heavy and light oil cracked):
100 blue/min = plastic 5/s (3 plants of 2/s) + sulfur 0.83/s (1 plant) = gas 62.5/s
= 3.2 refineries (4) = crude 64.1/s; heavy cracking 1, light cracking 4 (3.4 needed at 4 refineries).
"""
import json
import math
import sys

from .layout import PLANS, STEP, OPPOSITE  # noqa: F401
from .oil_fields import EXTENT

# Unit N: the cell it serves and its kind. anchor = (U, gy) of the refinery rows when they do not
# follow from the cell's gates: the rows of the unit of the retired v2-cell-1b / 1c (docs/oil2.md 11),
# where the trunks of oil-f-m166-m1380 / oil-f-m325-1263 end (row gy+24).
UNITS = [
    {"cell": "v2-cell-1a", "kind": "blue"},
    {"cell": "v2-yellow-1", "kind": "yellow", "anchor": (-169, 60)},
    {"cell": "v2-purple-1", "kind": "purple", "anchor": (-13, 288)},
]
CELLS = [u["cell"] for u in UNITS]
# The machine rows of each kind (unit columns: x = U + c). plastic_col: the plastic belt goes north
# on it; coal_col: the coal gate's column. sulfur: what the sulfur plant feeds (None: no plant).
KINDS = {
    "blue": {"plastic_plants": [3, 7, 11], "plastic_col": 0, "coal_col": 1, "sulfur": "gate"},
    "purple": {"plastic_plants": [-1, 3, 7, 11], "plastic_col": -2, "coal_col": -1, "sulfur": None},
    "yellow": {"plastic_plants": [3, 7, 11], "plastic_col": 0, "coal_col": 1, "sulfur": "annex"},
}
BATTERY_PLANTS = 2
BATTERY_JOIN = 4            # the batteries enter the battery|steel gate column this many rows south of the gate
FEED_HOLD = 40              # rows kept free south of the plate gates and the annex's input gates
CHUNK = 32                  # search margins of the pipe router: one chunk
SPM = 100                   # blue packs a minute a unit feeds

# Unit geometry, relative to its west column U = sulfur gate x + 2 and its chem row top C = gy + 5.
PLASTIC_COL, SULFUR_COL = 0, 1          # product belts go north on these columns
SULFUR_PLANT = 3
PLASTIC_PLANTS = [3, 7, 11]             # refinery row, facing north, gas from the header above
REFINERIES = [15, 21, 27, 33]
LIGHT_CRACKERS = 4
CHEM_PITCH = 7
ROWS = {"T": 3, "C": 5, "R": 18}        # unit top, chem row, refinery row, below the gate row


def kind(n):
    if n >= len(UNITS):
        raise SystemExit(f"unit {n}: no cell; add one to UNITS in agent/oil_block.py")
    return UNITS[n]["kind"]


def cell(n):
    """The cell unit n serves: {name, gy, plastic, sulfur, lanes (plate gate columns), box, apron
    (blue: x1, y1, x2, y2 exclusive: the ground kept for this unit), rates {item: per minute}};
    purple/yellow also battery (the battery|steel gate), fluids {fluid: gate tile}."""
    k = kind(n)
    name = CELLS[n]
    if k != "blue":
        return science_cell(name)
    sg = scale_gates()
    c = (sg.get("cells") or {}).get(name)
    if not c:
        raise SystemExit(f"{name} is not in runtime/scale-gates.json")
    hs = [h for h in sg.get("handovers", []) if h.get("to") == name]
    at = {h["item"]: tuple(h["at"]) for h in hs}
    pl, su = at.get("plastic-bar"), at.get("sulfur")
    if not (pl and su) or pl[1] != su[1] or su[0] != pl[0] + 3:
        raise SystemExit(f"{name}: expected plastic and sulfur gates 3 apart on one row, got {pl} {su}")
    if not c.get("apron"):
        raise SystemExit(f"{name}: no refinery apron (the scale agent found no free ground)")
    return {"name": name, "gy": pl[1], "plastic": pl, "sulfur": su, "box": c.get("box"), "apron": tuple(c["apron"]),
            "lanes": sorted(h["at"][0] for h in hs if tuple(h["at"]) not in (pl, su)),
            "rates": {h["item"]: h["need"] for h in hs}, "spm": c.get("spm", SPM)}


def science_cell(name):
    """A pack cell of agent/science2.py from its saved plan's x: gates {key: {items, at}} and
    fluid_gates {fluid: {at, per_min}} on its south edge."""
    path = PLANS / f"{name}.json"
    if not path.exists():
        raise SystemExit(f"{path} does not exist: agent/science2.py writes it (bin/science2 plans --save)")
    x = json.loads(path.read_text(encoding="utf-8")).get("x") or {}
    g = x.get("gates") or {}
    if "plastic-bar" not in g:
        raise SystemExit(f"{name}: no plastic gate in its plan")
    mine = ("plastic-bar", "battery|steel-plate")
    rates = {}
    for key in mine:
        for item, r in (g.get(key, {}).get("items") or {}).items():
            rates[item] = rates.get(item, 0) + r
    fluids = {f: tuple(v["at"]) for f, v in (x.get("fluid_gates") or {}).items()}
    for f, v in (x.get("fluid_gates") or {}).items():
        rates[f] = v["per_min"]
    return {"name": name, "gy": x["gate_y"], "plastic": tuple(g["plastic-bar"]["at"]), "sulfur": None,
            "battery": tuple(g["battery|steel-plate"]["at"]) if "battery|steel-plate" in g else None,
            "fluids": fluids, "box": x.get("box"), "apron": None,
            "lanes": sorted(v["at"][0] for k, v in g.items() if k not in mine),
            "rates": rates, "spm": x.get("spm", SPM)}


def scale_gates():
    """runtime/scale-gates.json, written by agent/scale.py (`bin/scale wave N --save`)."""
    from .paths import RUNTIME
    path = RUNTIME / "scale-gates.json"
    if not path.exists():
        raise SystemExit(f"{path} does not exist: agent/scale.py writes it (bin/scale wave N --save)")
    return json.loads(path.read_text(encoding="utf-8"))


def gates(n):
    """The unit's anchor: gate_y = the row its geometry hangs from (gy), U = its west column."""
    u = UNITS[n] if n < len(UNITS) else None
    if u and u.get("anchor"):
        U, gy = u["anchor"]
        c = cell(n)
        return {"gate_y": gy, "plastic-bar": c["plastic"], "sulfur": None, "U": U}
    c = cell(n)
    return {"gate_y": c["gy"], "plastic-bar": c["plastic"], "sulfur": c["sulfur"], "U": c["sulfur"][0] + 2}


def linked(n):
    """The unit n shares its crude and water with (the nearest earlier unit of its row), or None."""
    g = gates(n)
    best = None
    for k in range(n):
        try:
            h = gates(k)
        except SystemExit:          # a unit whose cell cannot be read (no apron, no plan) links nothing
            continue
        d = abs(h["U"] - g["U"])
        # one crude header for both must stay inside the pipeline extent (the game's 320)
        if h["gate_y"] == g["gate_y"] and d + unit_width() <= EXTENT and (best is None or d < best[0]):
            best = (d, k)
    return best and best[1]


def unit_width():
    """Columns a unit's machines and headers take (from its geometry)."""
    return max(chem_columns()) + 7


def crude_row(n):
    return gates(n)["gate_y"] + ROWS["R"] + 6


def district_home(n=0):
    """A point on the crude header of unit n (for route lengths). LookupError when the unit's cell
    cannot be read (oil_fields.home_point falls back to its default)."""
    try:
        g = gates(n)
    except SystemExit as e:
        raise LookupError(str(e)) from None
    return (g["U"] + unit_width() // 2, crude_row(n))


def _recipe(name):
    """A recipe as oil_fields.recipes() gives it (energy, ingredients, products)."""
    from .oil_fields import recipes
    R = recipes()
    if name in R:
        return R[name]
    from .oil import PROTOS
    return PROTOS.recipe(name)


def placed(k):
    """Machines a unit of kind k has: {name: count}."""
    K = KINDS[k]
    return {"plastic plants": len(K["plastic_plants"]), "sulfur plants": 1 if K["sulfur"] else 0,
            "acid plants": 1 if k == "yellow" else 0, "lubricant plants": 1 if k == "yellow" else 0,
            "battery plants": BATTERY_PLANTS if k == "yellow" else 0}


def sizing(rates=None, k="blue"):
    """The unit's machine counts from the recipes for the cell's oil products (per minute; default:
    SPM blue packs): {name: (needed, placed)} and rates per second. rates: plastic-bar, sulfur (on a
    belt), sulfuric-acid (by pipe), lubricant (by pipe), battery (on a belt; its acid is made here too)."""
    from .oil_fields import _amounts
    rates = rates or {"plastic-bar": SPM * 3, "sulfur": SPM * 0.5}   # a pack: 1.5 advanced circuits x 2 plastic, 1/2 sulfur
    amt = lambda r, key, item: _amounts(_recipe(r), key)[item]
    per_s = lambda r, item: amt(r, "products", item) / _recipe(r)["energy"]     # one machine at speed 1
    plastic = rates.get("plastic-bar", 0) / 60
    battery = rates.get("battery", 0) / 60
    lube = rates.get("lubricant", 0) / 60
    acid = rates.get("sulfuric-acid", 0) / 60
    if battery:
        acid += battery * amt("battery", "ingredients", "sulfuric-acid") / amt("battery", "products", "battery")
    sulfur_belt = rates.get("sulfur", 0) / 60
    sulfur = sulfur_belt + (acid * amt("sulfuric-acid", "ingredients", "sulfur") / amt("sulfuric-acid", "products", "sulfuric-acid")
                            if acid else 0)
    pl, su = _recipe("plastic-bar"), _recipe("sulfur")
    pl_gas = _amounts(pl, "ingredients")["petroleum-gas"] / _amounts(pl, "products")["plastic-bar"]
    su_gas = _amounts(su, "ingredients")["petroleum-gas"] / _amounts(su, "products")["sulfur"]
    gas = plastic * pl_gas + sulfur * su_gas
    a = _recipe("advanced-oil-processing")
    ai, ao = _amounts(a, "ingredients"), _amounts(a, "products")
    t = a["energy"]
    h, l = _recipe("heavy-oil-cracking"), _recipe("light-oil-cracking")
    hi, ho, li, lo = _amounts(h, "ingredients"), _amounts(h, "products"), _amounts(l, "ingredients"), _amounts(l, "products")
    # gas a refinery makes with its oils cracked, per second
    heavy_s, light_s = ao["heavy-oil"] / t, ao["light-oil"] / t
    light_tot = light_s + heavy_s * ho["light-oil"] / hi["heavy-oil"]
    gas_ref = ao["petroleum-gas"] / t + light_tot * lo["petroleum-gas"] / li["light-oil"]
    # heavy oil drawn as lubricant is not cracked: the gas it would have given is made by more crude
    lube_heavy = lube * (amt("lubricant", "ingredients", "heavy-oil") / amt("lubricant", "products", "lubricant") if lube else 0)
    gas_lost = lube_heavy * ho["light-oil"] / hi["heavy-oil"] * lo["petroleum-gas"] / li["light-oil"]
    refs = (gas + gas_lost) / gas_ref
    n_ref = len(REFINERIES)
    heavy_need = (n_ref * heavy_s - lube_heavy) / (hi["heavy-oil"] / h["energy"])
    light_need = (n_ref * light_s + (n_ref * heavy_s - lube_heavy) * ho["light-oil"] / hi["heavy-oil"]) / (li["light-oil"] / l["energy"])
    have = placed(k)
    water = refs * ai["water"] / t + refs * heavy_s / hi["heavy-oil"] * hi["water"] \
        + refs * light_tot / li["light-oil"] * li["water"] + sulfur * _amounts(su, "ingredients")["water"] / _amounts(su, "products")["sulfur"]
    out = {"plastic/s": plastic, "sulfur/s": sulfur, "gas/s": gas, "crude/s": refs * ai["crude-oil"] / t,
           "water/s": water, "coal/s": plastic * _amounts(pl, "ingredients")["coal"] / _amounts(pl, "products")["plastic-bar"],
           "refineries": (refs, n_ref), "heavy cracking": (heavy_need, 1), "light cracking": (light_need, LIGHT_CRACKERS),
           "plastic plants": (plastic / (_amounts(pl, "products")["plastic-bar"] / pl["energy"]), have["plastic plants"]),
           "sulfur plants": (sulfur / (_amounts(su, "products")["sulfur"] / su["energy"]), have["sulfur plants"])}
    if acid or lube or battery:
        out["water/s"] += acid / amt("sulfuric-acid", "products", "sulfuric-acid") * amt("sulfuric-acid", "ingredients", "water")
        out.update({"acid/s": acid, "lubricant/s": lube, "battery/s": battery,
                    "iron/s": acid / amt("sulfuric-acid", "products", "sulfuric-acid") + battery,
                    "copper/s": battery,
                    "acid plants": (acid / per_s("sulfuric-acid", "sulfuric-acid"), have["acid plants"]),
                    "lubricant plants": (lube / per_s("lubricant", "lubricant"), have["lubricant plants"]),
                    "battery plants": (battery / per_s("battery", "battery"), have["battery plants"])})
    return out


def chem_columns():
    """Columns of the chemical plants (sulfur, heavy cracking, light cracking x4) such that no gas or
    oil dive of a plant runs on a column where a refinery dives (its heavy and light outlets)."""
    forbidden = {r + d for r in REFINERIES for d in (0, 2)}
    cols, x = [SULFUR_PLANT], SULFUR_PLANT
    for kind in ["heavy"] + ["light"] * LIGHT_CRACKERS:
        x += CHEM_PITCH
        while (kind == "light" and x in forbidden) or (kind == "heavy" and x + 4 in forbidden):
            x += 1
        cols.append(x)
    return cols


def hop_line(p, y, keep, fluid, plain_tail=False):
    """A header on row y through the columns `keep` (plain pipes there): between two of them a
    pipe-to-ground pair, so the tiles between stay walkable. With plain_tail the last stretch is
    plain pipe (an inlet others join anywhere)."""
    from .oil import _dive  # noqa: F401  (same module family: pairs are laid like _dive does)
    keep = sorted(keep)
    for k, (u, v) in enumerate(zip(keep, keep[1:])):
        last = k == len(keep) - 2
        start = u + 1 if (u, y) in p.tiles else u
        if (last and plain_tail) or v - u < 4:
            p.line((start, y), (v, y), fluid)
            continue
        if start == u:
            p.lay_pipe((u, y), fluid)
        p.lay_pipe((u + 1, y), fluid, "pipe-to-ground", "west")
        p.lay_pipe((v - 1, y), fluid, "pipe-to-ground", "east")
        for xx in range(u + 2, v - 1):
            p.dive[(xx, y)].add("x")
        p.lay_pipe((v, y), fluid)


def corridor(k):
    """Tiles kept free for the plate feeds of unit k's cell: its plate lane columns from the gate
    row south (blue: down to the unit's crude rows; purple/yellow: FEED_HOLD rows past the unit)."""
    c = cell(k)
    if kind(k) == "blue":
        y2 = c["gy"] + ROWS["R"] + 10
    else:
        y2 = max(c["gy"], gates(k)["gate_y"] + ROWS["R"]) + FEED_HOLD
    return {(x, y) for x in c["lanes"] for y in range(c["gy"] + 1, y2)}


def pole_spot(p, t):
    """t, or the tile below or above it when another plan has a pole of another kind on t (the
    two would overlap: the game has one entity per tile)."""
    for q in (t, (t[0], t[1] + 1), (t[0], t[1] - 1)):
        other = p.reserved.get(q, ("", ""))[1]
        if "electric-pole" not in other or other == "small-electric-pole":
            return q
    return t


def unit(n, quiet=True):
    """Refinery unit n as a FluidPlan (not saved)."""
    from . import oil
    from .oil import FluidPlan, _dive
    k = kind(n)
    K = KINDS[k]
    g, ce = gates(n), cell(n)
    gy = g["gate_y"]                        # the unit's geometry row (blue: the cell's gate row)
    cgy = ce["gy"]                          # the cell's gate row
    px = g["plastic-bar"][0]
    sx = g["sulfur"][0] if g["sulfur"] else None
    U, T = g["U"], gy + ROWS["T"]
    C, R = gy + ROWS["C"], gy + ROWS["R"]
    G, H, L = R - 2, R - 4, R - 6
    CR, WR = R + 6, R + 8
    PL, PC, CC = K["plastic_plants"], K["plastic_col"], K["coal_col"]
    name = f"oil-block-{n}"
    sz = sizing(ce["rates"], k)
    p = FluidPlan(name, "")
    # Another plan's pole of another kind is not ours to share: Plan.wire would put a small pole on
    # its tile (the same pole twice is fine, a small and a medium one on one tile overlap).
    for t, (plan, item) in list(p.reserved.items()):
        if "electric-pole" in item and item != "small-electric-pole":
            p.reserved[t] = (plan, item + " (foreign)")
    for key, v in sz.items():
        if isinstance(v, tuple) and v[0] > v[1] + 1e-9:
            p.problems.append(f"{key}: {v[0]:.2f} needed for {ce['name']}, the unit has {v[1]}")
    # Keep the plate lanes south of the gates free (other units' cells too).
    for j in range(len(UNITS)):
        try:
            p.held |= corridor(j)
        except SystemExit:
            if j == n:
                raise
    cols = chem_columns()
    sul, heavy, lights = cols[0], cols[1], cols[2:]
    chem_cols = cols if K["sulfur"] else cols[1:]
    a = lambda c: U + c                     # unit column -> x
    p.phase = 0
    # Machines.
    refs = [p.machine("oil-refinery", a(c), R, recipe="advanced-oil-processing") for c in REFINERIES]
    plastic = [p.machine("chemical-plant", a(c), R, recipe="plastic-bar") for c in PL]
    chem = {heavy: p.machine("chemical-plant", a(heavy), C, recipe="heavy-oil-cracking")}
    if K["sulfur"]:
        chem[sul] = p.machine("chemical-plant", a(sul), C, recipe="sulfur")
    for c in lights:
        chem[c] = p.machine("chemical-plant", a(c), C, recipe="light-oil-cracking")
    if any(v is None for v in refs + plastic + list(chem.values())):
        return p
    p.phase = 1
    # Headers.
    p.line((a(PL[0]), G), (a(max(lights)), G), "petroleum-gas")
    p.line((a(heavy + 4), H), (a(REFINERIES[-1]), H), "heavy-oil")
    p.line((a(heavy), L), (a(max(lights) + 4), L), "light-oil")
    # Crude and water headers hop underground between the refineries' pipes: builders walk in
    # through the gaps to the refineries in the middle.
    hop_line(p, CR, [a(r + 3) for r in REFINERIES] + [a(max(lights) + 6)], "crude-oil", plain_tail=True)
    hop_line(p, WR, [a(r + 1) for r in REFINERIES], "water")
    for nref in refs:
        (t, _, _), = p.ports(nref, "heavy-oil")
        _dive(p, t[0], t[1], H + 1, "heavy-oil")
        (t, _, _), = p.ports(nref, "light-oil")
        _dive(p, t[0], t[1], L + 1, "light-oil")
        (t, _, _), = p.ports(nref, "petroleum-gas")
        p.lay_pipe(t, "petroleum-gas")
        (t, _, _), = p.ports(nref, "crude-oil")
        p.lay_pipe(t, "crude-oil")
        (t, _, _), = p.ports(nref, "water")
        _dive(p, t[0], t[1], WR - 1, "water")
    for npl in plastic:
        (t, _, _), = p.ports(npl, "petroleum-gas")
        p.lay_pipe(t, "petroleum-gas")
    # Chemical plants: water from a chain on top, oil or gas down a riser on the right into its header.
    for c in chem_cols:
        x = a(c)
        oil_in = {sul: "petroleum-gas", heavy: "heavy-oil"}.get(c, "light-oil")
        p.lay_pipe((x, C - 1), "water")
        p.lay_pipe((x, C - 2), "water")
        for t in [(x + 2, C - 1), (x + 3, C - 1)] + [(x + 4, yy) for yy in range(C - 1, L - 1)]:
            p.lay_pipe(t, oil_in)
        if oil_in == "light-oil":
            p.lay_pipe((x + 4, L - 1), oil_in)
        else:
            _dive(p, x + 4, L - 1, (H if oil_in == "heavy-oil" else G) - 1, oil_in)
        if c == heavy:                                         # light oil out, down into its header
            for yy in range(C + 3, L):
                p.lay_pipe((x, yy), "light-oil")
        elif c in lights:                                      # gas out, under light and heavy
            _dive(p, x, C + 3, G - 1, "petroleum-gas")
    for u, v in zip(chem_cols, chem_cols[1:]):
        p.lay_pipe((a(u) + 1, C - 2), "water", "pipe-to-ground", "west")
        p.lay_pipe((a(v) - 1, C - 2), "water", "pipe-to-ground", "east")
        for xx in range(a(u) + 2, a(v) - 1):
            p.dive[(xx, C - 2)].add("x")
    # The chain joins the water header east of everything.
    p.connect(((a(max(cols)) + 1, C - 2), "west"), p.network_goals("water", box=(a(REFINERIES[0]), WR, a(REFINERIES[-1] + 1), WR)),
              "water", margin=CHUNK // 2)
    # Poles (after the pipes: the wire search keeps off them).
    p.phase = 0
    chem_poles = [(a(SULFUR_PLANT - 1), C + 2)] + [(a(c + 3), C + 1) for c in cols]
    row_poles = [(a(min(2, PL[0] + 2)), R + 3)] + [(a(c + 3), R + 3) for c in PL] + [(a(c + 5), R + 2) for c in REFINERIES[:-1]]
    chem_poles = [pole_spot(p, t) for t in chem_poles]
    row_poles = [pole_spot(p, t) for t in row_poles]
    for t in chem_poles + row_poles:
        p.add("small-electric-pole", *t)
    for u, v in list(zip(chem_poles, chem_poles[1:])) + list(zip(row_poles, row_poles[1:])):
        if math.dist(u, v) > 7.5:
            p.wire(u, v)
    p.wire((a(SULFUR_PLANT + 3), C + 1), (a(2), R + 3))
    p.phase = 2
    # Items: sulfur out on the west, plastic out and coal in under the plastic plants.
    if K["sulfur"]:
        p.add("fast-inserter", a(SULFUR_PLANT - 1), C + 1, drop="west")
    for c in PL:
        p.add("fast-inserter", a(c), R + 3, drop="south")           # plastic onto the near belt
        p.add("long-handed-inserter", a(c + 1), R + 3, drop="north")  # coal from the far belt
    coal_gate = (a(CC), R + 6)
    p.belt([coal_gate, (a(CC), R + 5), (a(PL[-1] + 2), R + 5)], last="east")
    annex = None
    if k == "blue":
        p.belt([(a(PL[-1] + 2), R + 4), (a(PC), R + 4), (a(PC), gy + 2),
                (px, gy + 2), (px, gy + 1)], last="north")
        p.belt([(a(SULFUR_COL), C + 1), (a(SULFUR_COL), gy + 1), (sx, gy + 1)], last="north")
    elif k == "purple":
        # plastic west under the plants to column U-2, then north by search (under the feeds that
        # cross it) into the plastic gate
        p.belt([(a(PL[-1] + 2), R + 4), (a(PC), R + 4)], last="north")
        p.route((a(PC), R + 3), (px, cgy + 1), last="north")
    else:
        annex = yellow_annex(p, n, ce, a, C, R, H, WR)
    p.phase = 3
    # Crude and water: unit 0 has the offshore pump, the others link to the unit west of them.
    link = linked(n)
    if link is None:
        spots = oil.offshore_spots(p, (a(REFINERIES[-1] + 1), WR))
        if not spots:
            p.problems.append("no shore for an offshore pump on the map")
        else:
            land, d, back = spots[0]
            p.machine("offshore-pump", *land, dir=d)
            p.connect((back, d), p.network_goals("water", box=(a(REFINERIES[0]), WR, a(REFINERIES[-1] + 1), WR)),
                      "water", margin=CHUNK, avoid=p.held)
            near = min(((t[0] + dx, t[1] + dy) for t in p.tiles if p.entities[p.tiles[t]]["item"] == "small-electric-pole"
                        for dx, dy in ((0, 0),)), key=lambda t: math.dist(t, land))
            spot = next(((land[0] + dx, land[1] + dy) for dx, dy in ((1, 0), (-1, 0), (0, -1), (1, -1), (-1, -1)) if p._can(land[0] + dx, land[1] + dy)), None)
            if spot:
                p.wire(near, spot)
    else:
        pu = gates(link)["U"]
        w = unit_width()
        for fluid, row, box in (("crude-oil", CR, (pu, CR, pu + w, CR)), ("water", WR, (pu, WR - 1, pu + w, WR))):
            goals = p.network_goals(fluid, foreign="only", box=box)
            west = (a(REFINERIES[0] + (3 if fluid == "crude-oil" else 1)) - 1, row)
            p.connect((west, "east"), goals, fluid, margin=CHUNK, avoid=p.held)
        near = min((t for t in p.reserved if p.reserved[t] == (f"oil-block-{link}", "small-electric-pole")),
                   key=lambda t: math.dist(t, (a(2), R + 3)), default=None)
        if near is None:
            p.problems.append(f"unit {link} must be saved first (its poles carry this unit's power)")
        else:
            p.wire(near, (a(2), R + 3))
    if link is None:
        from .oil_fields import grid_link
        grid_link(p, (a(2), R + 3))
    if k == "blue":
        # Everything but pipes, poles, the pump and the two product belts' turns stays on the apron.
        ax1, ay1, ax2, ay2 = ce["apron"]
        free_items = {"pipe", "pipe-to-ground", "small-electric-pole", "offshore-pump"}
        for t, i in p.tiles.items():
            e = p.entities[i]
            if ax1 <= t[0] < ax2 and ay1 <= t[1] < ay2 or e["item"] in free_items:
                continue
            if e["item"] == "transport-belt" and t[1] in (gy + 1, gy + 2) and px <= t[0] < ax1:
                continue
            p.problems.append(f"{e['item']} at {t} is off the apron {ce['apron']} of {ce['name']}")
    water_from = "from its offshore pump." if link is None else f"from unit {link}."
    if k == "blue":
        p.description = (f"Refinery unit {n} (agent/oil_block.py, docs/oil2.md): {len(REFINERIES)} refineries on advanced "
                         f"processing, 1 heavy and {LIGHT_CRACKERS} light crackers, {len(PL)} plastic plants, 1 sulfur plant: "
                         f"plastic {sz['plastic/s']:.1f}/s and sulfur {sz['sulfur/s']:.2f}/s for the blue rows "
                         f"({ce['spm']:g} packs/min) of {ce['name']} at its gates ({px},{gy}) and ({sx},{gy}); crude {sz['crude/s']:.1f}/s from the "
                         f"district header (row {CR}), coal {sz['coal/s'] * 60:.0f}/min at the coal gate {coal_gate} (north-facing), water "
                         + water_from)
        gates_meta = {"plastic-bar": [px, gy], "sulfur": [sx, gy]}
    elif k == "purple":
        p.description = (f"Refinery unit {n} (agent/oil_block.py, docs/science-v2.md): {len(REFINERIES)} refineries on advanced "
                         f"processing, 1 heavy and {LIGHT_CRACKERS} light crackers, {len(PL)} plastic plants: plastic "
                         f"{sz['plastic/s'] * 60:.0f}/min on one belt into the plastic gate ({px},{cgy}) of {ce['name']} "
                         f"({ce['spm']:g} packs/min); crude {sz['crude/s']:.1f}/s from the header (row {CR}), coal "
                         f"{sz['coal/s'] * 60:.0f}/min at the coal gate {coal_gate} (north-facing), water " + water_from)
        gates_meta = {"plastic-bar": [px, cgy]}
    else:
        p.description = (f"Refinery unit {n} (agent/oil_block.py, docs/science-v2.md): {len(REFINERIES)} refineries on advanced "
                         f"processing, crackers, {len(PL)} plastic plants, 1 sulfur plant; annex by the gates of {ce['name']}: "
                         f"1 sulfuric acid, {BATTERY_PLANTS} battery and 1 lubricant plant. Plastic {ce['rates'].get('plastic-bar', 0):.0f}/min "
                         f"into ({px},{cgy}); batteries {ce['rates'].get('battery', 0):.0f}/min on the west lane and steel "
                         f"{ce['rates'].get('steel-plate', 0):.0f}/min on the east lane (the steel feed's) into {tuple(ce['battery'])}; acid "
                         f"{ce['rates'].get('sulfuric-acid', 0):.0f}/min and lubricant {ce['rates'].get('lubricant', 0):.0f}/min by pipe to "
                         f"{ce['fluids'].get('sulfuric-acid')} and {ce['fluids'].get('lubricant')}. In: crude {sz['crude/s']:.1f}/s on row {CR}, "
                         f"coal {sz['coal/s'] * 60:.0f}/min at {coal_gate}, iron|copper {sz['iron/s'] * 60:.0f}|{sz['copper/s'] * 60:.0f}/min "
                         f"at {annex['ic_gate'] if annex else '-'} (west-facing; iron on one lane, copper on the other); the batteries join the gate "
                         f"column at {annex['battery_join'] if annex else '-'} heading north, the steel feed lays the column on and puts steel "
                         f"on its east lane. Water "
                         + water_from)
        gates_meta = {"plastic-bar": [px, cgy], "battery|steel-plate": list(ce["battery"]),
                      **{f: list(t) for f, t in ce["fluids"].items()}}
    meta = {"kind": "oil-block", "unit": n, "unit_kind": k, "cell": ce["name"], "gate_y": gy, "cell_gate_y": cgy,
            "crude_row": CR, "water_row": WR, "gates": gates_meta, "coal_gate": list(coal_gate),
            "crude_header": [a(REFINERIES[0] + 3), CR, a(max(lights) + 6), CR],
            "rates": {key: round(v, 3) for key, v in sz.items() if not isinstance(v, tuple)}}
    if annex:
        meta["inputs"] = {"iron-plate|copper-plate": list(annex["ic_gate"])}
        meta["battery_join"] = list(annex["battery_join"])
    p.meta = {"x": meta}
    return p


# The yellow unit's annex: a row of four chemical plants facing east just north of the unit's
# chem row, origin (x0, r) = (U + ANNEX[0], gy + ANNEX[1]) (docs/science-v2.md "製油所ユニット"):
#   row r-1  sulfur belt end (from the unit's sulfur plant), lifted by a long-handed inserter into the acid plant
#   row r    iron|copper input belt, west from its gate (x0+14, r); inserters on row r+1 into the plants
#   rows r+2..r+4  battery 1 (x0), battery 2 (x0+5), sulfuric acid (x0+10), lubricant (x0+16)
#   row r+5  the battery plants' output inserters; row r+6 the battery belt, west, then by search into
#            the battery|steel gate column at (bx, by+4) heading north (batteries on its west lane)
# Facing east every plant has its fluid inputs on its east side and outputs on its west side: the
# acid plant's output (x0+9) meets battery 2's input (x0+8) and, by a pipe-to-ground pair on row r+1
# under battery 2's inserter, battery 1's (x0+3). Water (x0+13) and heavy oil (x0+19) come from the
# unit below, acid and lubricant go by search to the cell's fluid gates.
ANNEX = (20, -4)


def yellow_annex(p, n, ce, a, C, R, H, WR):
    bx, by = ce["battery"]
    px, pgy = ce["plastic"]
    gy = gates(n)["gate_y"]
    x0, r = a(ANNEX[0]), gy + ANNEX[1]
    ic_gate = (x0 + 14, r)
    cy = r + 3
    b1 = p.machine("chemical-plant", x0, r + 2, dir="east", recipe="battery")
    b2 = p.machine("chemical-plant", x0 + 5, r + 2, dir="east", recipe="battery")
    acid = p.machine("chemical-plant", x0 + 10, r + 2, dir="east", recipe="sulfuric-acid")
    lube = p.machine("chemical-plant", x0 + 16, r + 2, dir="east", recipe="lubricant")
    if None in (b1, b2, acid, lube):
        return None
    ports = {nm: {f: t for t, _, f in p.ports(m) if f} for nm, m in (("b1", b1), ("b2", b2), ("acid", acid), ("lube", lube))}
    want = {"b1": {"sulfuric-acid": (x0 + 3, cy - 1)}, "b2": {"sulfuric-acid": (x0 + 8, cy - 1)},
            "acid": {"sulfuric-acid": (x0 + 9, cy - 1), "water": (x0 + 13, cy - 1)},
            "lube": {"lubricant": (x0 + 15, cy - 1), "heavy-oil": (x0 + 19, cy - 1)}}
    if ports != want:
        p.problems.append(f"annex: fluid ports {ports}, expected {want}")
        return None
    # items
    p.belt([ic_gate, (x0, r)], last="west")
    p.add("inserter", x0 + 1, r + 1, drop="south")                   # iron|copper -> battery 1
    p.add("inserter", x0 + 6, r + 1, drop="south")                   # iron|copper -> battery 2
    p.add("inserter", x0 + 11, r + 1, drop="south")                  # iron -> acid
    p.add("long-handed-inserter", x0 + 12, r + 1, drop="south")      # sulfur (row r-1) -> acid
    p.add("fast-inserter", x0 + 1, r + 5, drop="south")              # battery 1 -> battery belt
    p.add("fast-inserter", x0 + 6, r + 5, drop="south")              # battery 2 -> battery belt
    p.belt([(x0 + 6, r + 6), (x0, r + 6)], last="west")
    # acid: plant -> battery 2 -> (under battery 2's inserter) -> battery 1
    for t in [(x0 + 9, cy - 1), (x0 + 8, cy - 1), (x0 + 9, r + 1), (x0 + 3, cy - 1), (x0 + 3, r + 1)]:
        p.lay_pipe(t, "sulfuric-acid")
    p.lay_pipe((x0 + 4, r + 1), "sulfuric-acid", "pipe-to-ground", "west")
    p.lay_pipe((x0 + 8, r + 1), "sulfuric-acid", "pipe-to-ground", "east")
    for xx in range(x0 + 5, x0 + 8):
        p.dive[(xx, r + 1)].add("x")
    # poles: one in each gap, wired to the unit's chem row
    poles = [(x0 + 3, cy), (x0 + 8, cy), (x0 + 13, cy), (x0 + 15, cy)]
    for t in poles:
        p.add("small-electric-pole", *t)
    p.wire(poles[0], min(((a(c + 3), C + 1) for c in chem_columns()), key=lambda t: math.dist(t, poles[0])))
    # the battery|steel gate column above the batteries' join (the steel feed lays it too: same belt)
    p.belt([(bx, by + BATTERY_JOIN - 1), (bx, by + 1)], last="north")
    # plastic: north on the plastic column to the row above the chem row, then by search to the gate
    PL = KINDS["yellow"]["plastic_plants"]
    T1 = C - 3
    p.belt([(a(PL[-1] + 2), R + 4), (a(0), R + 4), (a(0), T1)], last="north")
    p.route((a(0), T1 - 1), (px, pgy + 1), last="north")
    # sulfur: from the sulfur plant's inserter to the annex (row r-1)
    p.route((a(SULFUR_COL), C + 1), (x0 + 12, r - 1), last="east")
    # batteries: from the annex by search into the gate column at (bx, by+4), heading north. The
    # output inserters drop on the belt's far (south) lane = its left lane; turns and undergrounds
    # keep it the left lane, which is the column's west lane. The steel feed (agent/pyfeed.py,
    # v2-feed-y-iron-0) side-loads steel onto its east lane from the east at (bx+1, by+3).
    p.route((x0 - 1, r + 6), (bx, by + BATTERY_JOIN), last="north")
    # fluids by search: water to the acid plant, heavy oil to the lubricant plant (both from the unit
    # below), acid and lubricant from the cell's fluid gates back to the annex's pipes
    unit_box = (a(0), C - 2, a(max(chem_columns()) + 6), WR)
    # the two long lines first (they need the annex's open sides), then water and heavy oil from below
    p.lay_pipe((x0 + 15, cy - 1), "lubricant")
    p.lay_pipe((x0 + 13, cy - 1), "water")
    fg = ce["fluids"]
    for fluid in ("sulfuric-acid", "lubricant"):
        gx, gy_ = fg[fluid]
        p.connect(((gx, gy_ + 1), "north"), p.network_goals(fluid, box=(x0, r, x0 + 20, r + 6)), fluid,
                  margin=CHUNK, avoid=p.held)
    p.connect(((x0 + 13, cy - 2), "south"), p.network_goals("water", box=unit_box), "water", margin=CHUNK, avoid=p.held)
    p.connect(((x0 + 19, cy - 1), "west"), p.network_goals("heavy-oil", box=unit_box), "heavy-oil", margin=CHUNK, avoid=p.held)
    return {"ic_gate": ic_gate, "battery_join": (bx, by + BATTERY_JOIN), "poles": poles}


def gate_lines(n):
    """Plan oil-block-N cut down to its plastic and sulfur product lines (columns U and U+1 up to the
    gate rows, and the two rows west into the gates): what the cell feed trunks join while the unit
    itself waits for a crude source. Reads the full design from runtime/oil-block-N.full.json (kept
    there the first time) or from the plan file."""
    from . import oil
    from .paths import RUNTIME
    from .oil import FluidPlan, footprint
    name = f"oil-block-{n}"
    full_path = RUNTIME / f"{name}.full.json"
    if full_path.exists():
        data = json.loads(full_path.read_text(encoding="utf-8"))
    else:
        data = json.loads((PLANS / f"{name}.json").read_text(encoding="utf-8"))
        if data.get("x", {}).get("gates_only"):
            raise SystemExit(f"{name} is gate-only and {full_path} is missing: regenerate the full unit (bin/oil2 block {n} --save)")
        full_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    x = data["x"]
    gy = x["gate_y"]
    px, sx = x["gates"]["plastic-bar"][0], x["gates"]["sulfur"][0]
    U = sx + 2
    C, R = gy + ROWS["C"], gy + ROWS["R"]
    keep = []
    for e in data["entities"]:
        if e["item"] != "transport-belt":
            continue
        tx, ty = math.floor(e["x"]), math.floor(e["y"])
        if (tx == U + PLASTIC_COL and gy + 2 <= ty <= R + 4) or (tx == U + SULFUR_COL and gy + 1 <= ty <= C + 1) \
                or (ty == gy + 2 and px <= tx < U) or (ty == gy + 1 and sx <= tx < U + SULFUR_COL) \
                or (tx == px and ty == gy + 1):
            keep.append(e)
    oil.register_sizes(["transport-belt"])
    p = FluidPlan(name, "")
    p.entities, p.order = keep, [0] * len(keep)
    p.tiles = {t: i for i, e in enumerate(keep) for t in footprint(e)}
    p.description = (f"Refinery unit {n}, gate lines only (agent/oil_block.py gate_lines): the plastic line up column {U} "
                     f"(rows {gy + 2}..{R + 4}) and west into the gate ({px},{gy}), the sulfur line up column {U + 1} "
                     f"(rows {gy + 1}..{C + 1}) and west into the gate ({sx},{gy}). The cell feed trunks from the main block "
                     f"join them; the unit's refineries wait for a crude source (full design: {full_path.name}).")
    p.meta = {"x": {**x, "gates_only": True}}
    return p


def main(args):
    if not args:
        print(__doc__)
        for k in range(len(CELLS)):
            try:
                sz = sizing(cell(k)["rates"], kind(k))
                print(f"unit {k} ({kind(k)}): {CELLS[k]} anchor {gates(k)} linked to {linked(k)}")
            except SystemExit as e:
                print(f"unit {k} ({kind(k)}): {CELLS[k]}: {e}")
                continue
            print("  ", json.dumps({key: (round(v[0], 2), v[1]) if isinstance(v, tuple) else round(v, 2) for key, v in sz.items()}))
        return
    nums = [int(a) for a in args if a.lstrip("-").isdigit()]
    for n in nums:
        p = gate_lines(n) if "--gates" in args else unit(n)
        if p.problems:
            if "-q" not in args:
                print(p.draw())
            raise SystemExit(f"{p.name}: cannot lay this out:\n  " + "\n  ".join(p.problems))
        if "-q" not in args:
            print(p.draw())
        print(p.name, len(p.entities), "entities:", p.bill())
        if "--save" in args:
            path = p.save(**p.meta)
            print(path)
            from . import oil2
            probs = oil2.check_files([p.name], verbose=False)
            print("check:", "; ".join(probs) if probs else "ok")
        else:
            import re
            def mine(q):
                m = re.search(r"at \((-?\d+), (-?\d+)\)", q)
                return not (("dives into" in q or "no partner" in q) and m and (int(m.group(1)), int(m.group(2))) not in p.tiles)
            probs = [q for q in p.check() if mine(q)]
            print("check:", "; ".join(probs) if probs else "ok")
