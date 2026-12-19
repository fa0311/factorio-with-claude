"""Production calculator: targets -> machines, bus rows, and a check of an existing plan.

  bin/ratio need TARGET ... [options]    the full tree: machines, item flows, ore, drills, furnaces, power, labs
  bin/ratio rows TARGET ... [options]    the bus rows for base.factory(), in bus order, with warnings
  bin/ratio check [PLAN] [options]       what a plan (default plans/factory.json) really makes, and what limits it
  bin/ratio factory [TARGET ...]         the sizing table of base.factory() (default red=30 green=30): what each
                                         row delivers with its inserters, the machines the targets need, and the
                                         research rate with the builders' depots full or being emptied
  bin/ratio fetch                        refresh the cache of game data (runtime/ratio-cache.json)

TARGET is ITEM=RATE: 30/min, 0.5/s, 100/30min, 1/2h. Short names: red green blue purple yellow,
and `rocket=1/40min` = the silo plus its 100 rocket parts in that time.

Options:
  --machine assembling-machine-1|2|3   assembler for crafting rows (default assembling-machine-2;
                                       recipes with a fluid get at least assembling-machine-2)
  --furnace stone|steel|electric       furnaces for smelting (default stone)
  --oil auto|basic|advanced            oil processing (auto: basic unless heavy/light oil is needed)
  --belt yellow|fast|express          belt of every lane (default yellow, transport-belt)
  --inserters basic|fast|none          inserters on the near belts (long-handed on the far ones);
                                       `none` ignores inserter throughput
  --supply ITEM=RATE                   (rows, check) what arrives on a source lane; default for
                                       rows = exactly what is needed, for check = read from the plans
  --offline                            use the cache only (default: fetch, fall back to the cache)

Everything (recipes, crafting speeds, belt speed, inserter speeds, lab speed, research unit times,
power) is read from the running game, cached under runtime/ so the calculator works offline.
Inserter throughput is estimated as 60 x rotation speed x hand size items/s (belt pickup is a few
percent slower).

Python API: rows(targets, machine=...) returns plain data; bus_rows(...) the tuples for Bus.row.
"""
import json
import math
import re
import sys
import time

from . import rcon
from .paths import LUA, ROOT, RUNTIME
from .techplan import Calc, Plan, PACKS, SHORT, fetch_tree

CACHE = RUNTIME / "ratio-cache.json"
ALIAS = {v: k for k, v in SHORT.items()}
ROW_CATS = {"crafting", "advanced-crafting", "crafting-with-fluid"}
SOURCE_SMELT = {"iron-plate", "copper-plate"}  # the furnace line at the bus start
FAR = {"N2", "S2"}
OUT_SLOT = "S1"
IN_SLOTS = ["N1", "N2", "S2"]          # with an output on S1 (as Bus.row picks it)
LAB_SLOTS = ["N1", "N2", "S1", "S2"]
MAX_ROW = 12                            # machines in one row before it gets awkwardly long
LAB_ROW = 8
FURNACES = {"stone": "stone-furnace", "steel": "steel-furnace", "electric": "electric-furnace"}


# ---------------------------------------------------------------- game data

def fetch():
    data = json.loads(rcon.lua((LUA / "observe" / "ratio.lua").read_text(), timeout=60))
    for r in data["recipes"].values():
        r["ingredients"] = r["ingredients"] if isinstance(r["ingredients"], list) else []
        r["products"] = r["products"] if isinstance(r["products"], list) else []
    tree = fetch_tree()
    out = {"data": data, "tree": tree, "fetched": time.strftime("%Y-%m-%d %H:%M:%S")}
    CACHE.write_text(json.dumps(out), encoding="utf-8")
    return out


def load(offline=False):
    if not offline:
        try:
            return fetch()
        except (OSError, ConnectionError, ValueError) as e:
            if not CACHE.exists():
                raise SystemExit(f"cannot reach the game ({e}) and there is no cache yet")
            print(f"(game not reachable: {e}; using the cache)", file=sys.stderr)
    if not CACHE.exists():
        raise SystemExit("no cache yet: run `bin/ratio fetch` once while the server is up")
    return json.loads(CACHE.read_text(encoding="utf-8"))


def parse_rate(text):
    """'30/min' '0.5/s' '100/30min' '1/2h' '12' (per minute) -> items per second."""
    m = re.fullmatch(r"([\d.]+)(?:/([\d.]*)\s*(s|sec|m|min|h|hour)?)?", text.strip())
    if not m:
        raise SystemExit(f"bad rate: {text}")
    amount, per, unit = float(m.group(1)), m.group(2), m.group(3) or "min"
    seconds = {"s": 1, "sec": 1, "m": 60, "min": 60, "h": 3600, "hour": 3600}[unit]
    return amount / ((float(per) if per else 1) * seconds)


def parse_targets(args, parts=100):
    out = {}
    for a in args:
        name, _, rate = a.partition("=")
        r = parse_rate(rate or "1/min")
        if name == "rocket":
            out["rocket-silo"] = out.get("rocket-silo", 0) + r
            out["rocket-part"] = out.get("rocket-part", 0) + r * parts
            continue
        name = ALIAS.get(name, name)
        out[name] = out.get(name, 0) + r
    return out


class Game:
    """The cached game data with the derived numbers the calculator uses."""

    def __init__(self, blob, machine="assembling-machine-2", furnace="stone", oil="auto", inserters="basic",
                 belt="transport-belt"):
        self.blob, self.data, self.tree = blob, blob["data"], blob["tree"]
        self.recipes, self.ms = self.data["recipes"], self.data["machines"]
        self.machine, self.furnace = machine, FURNACES.get(furnace, furnace)
        self.oil, self.inserters = oil, inserters
        belt = {"yellow": "transport-belt", "fast": "fast-transport-belt", "express": "express-transport-belt"}.get(belt, belt)
        self.belt_name = belt
        self.belt = self.data["belts"][belt] * 60 * 8   # 4 items per lane per tile, 2 lanes
        f = self.data["force"]
        stack = self.stack = 1 + f["inserter_stack"]   # hand size: 1 until a capacity bonus is researched
        ins = self.data["inserters"]
        near = {"basic": "inserter", "fast": "fast-inserter"}.get(inserters, "inserter")
        self.ins_rate = {s: 60 * ins[near if s in ("N1", "S1") else "long-handed-inserter"]["rotation"] * stack
                         for s in ("N1", "N2", "S1", "S2")}
        if inserters == "none":
            self.ins_rate = {s: 1e9 for s in self.ins_rate}
        self.ins_name = {s: (near if s in ("N1", "S1") else "long-handed-inserter") for s in self.ins_rate}
        self.lab_speed = self.ms["lab"]["speed"] * (1 + f["lab_speed"])
        self.calc = _Calc(self)
        self.fluids = {i[0] for r in self.recipes.values() for i in r["ingredients"] + r["products"]
                       if len(i) > 2 and i[2] == "fluid"}

    # --- recipes and machines

    def recipe(self, name):
        return self.recipes[name]

    def machine_for(self, recipe):
        cat = self.recipes[recipe]["categories"][0]
        if cat in ("crafting", "advanced-crafting"):
            return self.machine
        if cat == "crafting-with-fluid":
            return self.machine if self.machine != "assembling-machine-1" else "assembling-machine-2"
        if cat == "smelting":
            return self.furnace
        return {"chemistry": "chemical-plant", "oil-processing": "oil-refinery",
                "rocket-building": "rocket-silo"}.get(cat, self.machine)

    def solids(self, recipe):
        return [(i, a) for i, a, *k in self.recipes[recipe]["ingredients"] if (k[0] if k else "item") != "fluid"]

    def fluid_inputs(self, recipe):
        return [(i, a) for i, a, *k in self.recipes[recipe]["ingredients"] if k and k[0] == "fluid"]

    def product(self, recipe, item):
        return sum(a for p, a, *_ in self.recipes[recipe]["products"] if p == item)

    def crafts_per_machine(self, recipe, machine=None):
        m = machine or self.machine_for(recipe)
        return self.ms[m]["speed"] / self.recipes[recipe]["seconds"]

    def fit(self, recipe):
        """None if the recipe fits a bus row, else the reason."""
        cat = self.recipes[recipe]["categories"][0]
        if cat not in ROW_CATS:
            return f"{cat} (not an assembler)"
        reasons = []
        fl = self.fluid_inputs(recipe)
        if fl:
            reasons.append("fluid input " + ", ".join(i for i, _ in fl))
        if len(self.solids(recipe)) > 3:
            reasons.append(f"{len(self.solids(recipe))} solid inputs")
        return "; ".join(reasons) or None

    # --- research

    def techs_left(self, packs):
        """Mandatory techs still to research whose packs are all in `packs` (unit counts and times)."""
        plan = Plan(self.tree)
        techs = plan.techs
        names = [n for n in plan.remaining() if techs[n]["count"] and set(techs[n]["ingredients"]) <= set(packs)]
        if not names:  # all done: fall back to every mandatory tech of that kind
            names = [n for n in plan.mandatory if techs[n]["count"] and set(techs[n]["ingredients"]) <= set(packs)]
        return [(n, techs[n]["count"], techs[n]["seconds"], techs[n]["ingredients"]) for n in names]

    def unit_seconds(self, packs):
        left = self.techs_left(packs)
        units = sum(c for _, c, _, _ in left)
        return (sum(c * s for _, c, s, _ in left) / units if units else 30.0), left


class _Calc(Calc):
    """techplan's expander with a choice of oil processing and solid fuel."""

    def __init__(self, game):
        # techplan's Calc wants [name, amount] pairs; ours carry the item/fluid kind as well
        plain = {n: {**r, "ingredients": [i[:2] for i in r["ingredients"]], "products": [p[:2] for p in r["products"]]}
                 for n, r in game.recipes.items()}
        super().__init__({**game.data, "recipes": plain})
        self.game = game

    def recipe_for(self, item):
        if item == "solid-fuel" and self.game.oil == "basic":
            return "solid-fuel-from-petroleum-gas"
        return super().recipe_for(item)

    def _oil(self, fluids, raw, crafts):
        heavy_light = fluids.get("heavy-oil", 0) + fluids.get("light-oil", 0)
        mode = self.game.oil
        if mode == "auto":
            mode = "advanced" if heavy_light else "basic"
        if mode == "advanced" or heavy_light:
            return super()._oil(fluids, raw, crafts)
        r = self.recipes["basic-oil-processing"]
        n = fluids.get("petroleum-gas", 0) / sum(a for p, a, *_ in r["products"] if p == "petroleum-gas")
        crafts["basic-oil-processing"] = crafts.get("basic-oil-processing", 0) + n
        for i, a, *_ in r["ingredients"]:
            raw[i] = raw.get(i, 0) + a * n


# ---------------------------------------------------------------- the tree

def solve(g, targets):
    """targets {item: per second} -> dict with crafts/s per recipe, item flows, raw, machines."""
    raw, crafts = g.calc.expand(dict(targets))
    produced, consumed = {}, {}
    for r, n in crafts.items():
        for p, a, *_ in g.recipes[r]["products"]:
            produced[p] = produced.get(p, 0) + a * n
        for i, a, *_ in g.recipes[r]["ingredients"]:
            consumed[i] = consumed.get(i, 0) + a * n
    machines = {}
    for r, n in crafts.items():
        m = g.machine_for(r)
        machines[r] = (m, n / g.crafts_per_machine(r, m))
    return {"targets": targets, "crafts": crafts, "raw": raw, "produced": produced,
            "consumed": consumed, "machines": machines}


def resources(g, sol, lab_count=0):
    """Drills, pumpjacks, furnace fuel, electric power, steam engines and boilers."""
    ms, d = g.ms, g.data
    prod = 1 + d["force"]["mining_productivity"]
    drill_rate = ms["electric-mining-drill"]["speed"] * prod
    watts, fuel, by = 0.0, 0.0, {}
    for r, (m, count) in sol["machines"].items():
        spec = ms[m]
        if spec.get("burner"):
            fuel += count * spec["watts"] / d["coal_joules"]
        else:
            w = count * spec["watts"] + math.ceil(count - 1e-9) * spec.get("drain", 0)
            watts += w
            by[m] = by.get(m, 0) + w
    raw = dict(sol["raw"])
    ores = {k: v for k, v in raw.items() if k in d["mining"] and k != "crude-oil"}
    drills = {k: v / (drill_rate / d["mining"][k]) for k, v in ores.items()}
    pump_rate = 10 * ms["pumpjack"]["speed"]   # crude/s of a 100 % well
    pumps = raw.get("crude-oil", 0) / pump_rate
    w = sum(math.ceil(x - 1e-9) for x in drills.values()) * ms["electric-mining-drill"]["watts"]
    by["electric-mining-drill"] = w
    by["pumpjack"] = math.ceil(pumps - 1e-9) * ms["pumpjack"]["watts"]
    by["lab"] = lab_count * ms["lab"]["watts"]
    watts += w + by["pumpjack"] + by["lab"]
    boiler_coal = watts / d["coal_joules"]
    coal_total = raw.get("coal", 0) + fuel + boiler_coal
    coal_drills = coal_total / (drill_rate / d["mining"]["coal"])
    return {"drills": drills, "pumpjacks": pumps, "watts": watts, "by": by, "furnace_coal": fuel,
            "boiler_coal": boiler_coal, "engines": watts / d["steam_engine_watts"],
            "boilers": watts / d["boiler_watts"], "coal_total": coal_total, "coal_drills": coal_drills}


def labs_for(g, targets):
    packs = [p for p in PACKS if targets.get(p)]
    if not packs:
        return None
    avg, left = g.unit_seconds(packs)
    worst = []
    for n, count, sec, ing in left:
        u = min(targets[p] for p in ing)          # units/s if this tech got every pack made
        worst.append((u * sec / g.lab_speed, n, sec, u))
    units = max(targets[p] for p in packs) if "automation-science-pack" not in targets else targets["automation-science-pack"]
    labs = units * avg / g.lab_speed
    worst.sort(reverse=True)
    return {"packs": packs, "avg_seconds": avg, "units_per_s": units, "labs": labs,
            "worst": worst[0] if worst else None, "techs": len(left),
            "units_left": sum(c for _, c, _, _ in left)}


# ---------------------------------------------------------------- rows

def slot_rate(g, slot, near=None, far=None, double=()):
    """Items/s the inserters of one machine move on a belt slot: the inserter item of that slot
    (near: N1/S1, far: N2/S2; default what the Game was made with), hand size from the force's
    stack bonus, twice that where the row has a second inserter (`double`)."""
    name = (near if slot in ("N1", "S1") else far) or g.ins_name[slot]
    if g.inserters == "none":
        return 1e9, name
    per = 60 * g.data["inserters"][name]["rotation"] * g.stack
    return per * (2 if slot in double else 1), name


def per_machine(g, recipe, machine, inputs, output_slot="auto", double=(), both_sides=False,
                near=None, far=None, feeder=None):
    """Crafts/s one machine of a row can do, and what limits it (crafting or an inserter).

    The row options of Plan.machine_row / Bus.row: `double` (near belts with a second inserter),
    `both_sides` (the product leaves on S1 and S2), `near`/`far` (other inserter items), `feeder`
    (direct insertion: {"recipe", "inputs", "machine", "double", "inserters"}; the feeder's
    product comes down through `inserters` near inserters instead of from a belt)."""
    if output_slot == "auto":
        output_slot = out_slot(inputs)
    best, why = g.crafts_per_machine(recipe, machine), "crafting speed"
    solids = dict(g.solids(recipe))
    for slot, item in inputs.items():
        a = solids.get(item)
        if a:
            rate, name = slot_rate(g, slot, near, far, double)
            cap = rate / a
            if cap < best:
                best, why = cap, f"{'2 x ' if slot in double else ''}{name} on {slot} ({item} x{a:g} per craft)"
    if feeder:
        fr = feeder["recipe"]
        item = g.recipes[fr]["products"][0][0]
        a = solids.get(item, 0)
        if a:
            k = feeder.get("inserters", 2)
            rate, name = slot_rate(g, "N1", near, far)
            if rate * k / a < best:
                best, why = rate * k / a, f"{k} x {name} machine to machine ({item} x{a:g} per craft)"
            fcap, fwhy = per_machine(g, fr, feeder.get("machine", machine), feeder["inputs"], None,
                                     double=feeder.get("double", ()), near=near, far=far)
            fcap = fcap * g.product(fr, item) / a
            if fcap < best:
                best, why = fcap, f"its {fr} machine: {fwhy}"
    if output_slot:
        out = g.recipes[recipe]["products"][0]
        rate, name = slot_rate(g, output_slot, near, far, double)
        label = f"{'2 x ' if output_slot in double else ''}{name}"
        if both_sides:
            rate += slot_rate(g, "S2", near, far)[0]
            label += " + " + slot_rate(g, "S2", near, far)[1]
        cap = rate / out[1]
        if cap < best:
            best, why = cap, f"output {label} ({out[0]} x{out[1]:g} per craft)"
    return best, why


def row_options(row):
    """The per_machine keywords a row dict carries (rows from read_plan, factory_rows)."""
    return {k: row[k] for k in ("double", "both_sides", "near", "far", "feeder") if row.get(k)}


def row_inputs(g, row):
    """{item: amount per craft} a row takes off the bus (a feeder's inputs instead of its product)."""
    solids = dict(g.solids(row["recipe"]))
    out = {i: solids[i] for i in row["inputs"].values() if i in solids}
    fd = row.get("feeder")
    if fd:
        item = g.recipes[fd["recipe"]]["products"][0][0]
        per = solids.get(item, 0) / g.product(fd["recipe"], item)
        for i, a in g.solids(fd["recipe"]):
            if i in fd["inputs"].values():
                out[i] = out.get(i, 0) + a * per
    return out


def out_slot(inputs):
    """The belt Bus.row puts the product on: the first free of S1, N1, S2, N2."""
    return next((s for s in ("S1", "N1", "S2", "N2") if s not in inputs), None)


def choose_slots(g, recipe, machine, output=True):
    """Belts for the inputs: the assignment that lets one machine craft fastest (near belts have
    plain inserters, far belts long-handed ones, the product takes the first free of S1/N1/S2/N2);
    among equals, the highest-flow inputs on the near belts N1, then N2, S2."""
    from itertools import permutations
    ins = sorted(g.solids(recipe), key=lambda ia: -ia[1])
    base = {slot: i for slot, (i, _) in zip(IN_SLOTS, ins)}
    best, best_cap = base, per_machine(g, recipe, machine, base, out_slot(base) if output else None)[0]
    free = ("N1", "N2", "S1", "S2")
    if g.fluid_inputs(recipe):  # the pipe comes in at the middle of the south side, where S2's inserter would be
        free = ("N1", "N2")
        base = {slot: i for slot, (i, _) in zip(free, ins)}
        best_cap = per_machine(g, recipe, machine, base, out_slot(base) if output else None)[0]
        best = base
    for slots in permutations(free, len(ins)):
        cand = {slot: i for slot, (i, _) in zip(slots, ins)}
        if output and out_slot(cand) is None:
            continue
        cap = per_machine(g, recipe, machine, cand, out_slot(cand) if output else None)[0]
        if cap > best_cap * 1.0001:
            best, best_cap = cand, cap
    return {slot: best[slot] for slot in ("N1", "N2", "S1", "S2") if slot in best}


def rows(targets, machine="assembling-machine-2", furnace="stone", oil="auto", inserters="basic",
         belt="transport-belt", supply=None, blob=None, offline=False, simulated=True):
    """Bus rows for the targets. Plain data:
      rows:    [{"recipe", "n", "inputs" {slot: item}, "output", "machine", "exact", "speed_only",
                 "limit", "fits", "why", "fluids"}]  in bus order (labs last, recipe None)
      sources: {item: items/s that must arrive on a lane at the bus start}
      special: [{"recipe", "why", "proposal", ...}] recipes that are not rows
      warnings, sim (see simulate), need (solve's result), labs
    """
    g = Game(blob or load(offline), machine, furnace, oil, inserters, belt)
    if isinstance(next(iter(targets.values()), 0), str):
        targets = {k: parse_rate(v) for k, v in targets.items()}
    targets = {ALIAS.get(k, k): v for k, v in targets.items()}
    sol = solve(g, targets)
    crafts = sol["crafts"]
    # rows: assembler recipes with at most 3 solid inputs (those with a fluid are kept, flagged)
    row_recipes = [r for r in crafts if g.recipes[r]["categories"][0] in ROW_CATS and len(g.solids(r)) <= 3]
    made_by_row = {}
    for r in row_recipes:
        for p, _, *_ in g.recipes[r]["products"]:
            made_by_row[p] = r
    special, warnings = [], []
    for r in crafts:
        if r in row_recipes:
            continue
        special.append(_special(g, r, crafts[r], sol))

    # bus order: topological, shallow first, then the bigger flows
    level = {}

    def lvl(r):
        if r not in level:
            level[r] = 1 + max([lvl(made_by_row[i]) for i, _ in g.solids(r) if i in made_by_row] or [0])
        return level[r]

    order, done = [], set()
    left = set(row_recipes)
    while left:
        ready = [r for r in left if all(made_by_row.get(i) in done or i not in made_by_row for i, _ in g.solids(r))]
        if not ready:
            raise RuntimeError(f"cycle among rows {sorted(left)}")
        r = min(ready, key=lambda r: (lvl(r), -crafts[r], r))
        order.append(r)
        done.add(r)
        left.remove(r)

    out_rows = []
    for r in order:
        m = g.machine_for(r)
        product = g.recipes[r]["products"][0][0]
        inputs = choose_slots(g, r, m)
        cap, why = per_machine(g, r, m, inputs)
        speed_only = crafts[r] / g.crafts_per_machine(r, m)
        exact = crafts[r] / cap
        n = max(1, math.ceil(exact - 1e-6))
        fl = g.fluid_inputs(r)
        row = {"recipe": r, "n": n, "inputs": inputs, "output": product, "machine": m,
               "exact": exact, "speed_only": speed_only, "limit": why, "rate": crafts[r] * g.product(r, product),
               "fits": not fl, "fluids": [i for i, _ in fl], "why": g.fit(r)}
        if fl:
            row["proposal"] = _fluid_row_proposal(g, r)
        if n > MAX_ROW:
            warnings.append(f"{r}: {n} machines in one row ({3 * n} tiles wide); split it into two rows "
                            f"(Bus.row would then start a second {product} lane: Bus needs a way to merge "
                            f"the second row's output onto the first lane)")
        if exact > speed_only * 1.3:
            warnings.append(f"{r}: inserters limit it ({why}): {exact:.2f} machines instead of {speed_only:.2f}; "
                            f"fast inserters or direct insertion would save {n - math.ceil(speed_only - 1e-6)}")
        out_rows.append(row)

    # labs
    labs = labs_for(g, targets)
    if labs:
        packs = sorted(labs["packs"], key=lambda p: -targets[p])
        total = math.ceil(labs["labs"] - 1e-6)
        k = math.ceil(total / LAB_ROW)
        for j in range(k):
            n = total // k + (1 if j < total % k else 0)
            inputs = {slot: p for slot, p in zip(LAB_SLOTS, packs)}
            out_rows.append({"recipe": None, "n": n, "inputs": inputs, "output": None, "machine": "lab",
                             "exact": labs["labs"] * n / total, "fits": len(packs) <= 4,
                             "why": None if len(packs) <= 4 else f"{len(packs)} packs, a row has 4 belts",
                             "fluids": []})
        if len(packs) > 4:
            a, b = packs[-2], packs[-1]
            warnings.append(f"labs need {len(packs)} packs but a row has 4 belts: put {SHORT[a]} and {SHORT[b]} on one "
                            f"belt, one on each lane ({targets[a] * 60:g}+{targets[b] * 60:g}/min, far under a lane's "
                            f"{g.belt / 2:.1f}/s), or chain labs with inserters lab-to-lab")
    # what the bus must be given from outside the rows, and what blocks at its north end take off it
    sources = {}
    for r in order:
        for item, a in g.solids(r):
            if item not in made_by_row:
                sources[item] = sources.get(item, 0) + crafts[r] * a
    sinks = dict(targets)
    for sp in special:
        for item, a in sp["inputs"]:
            if item in made_by_row:
                sinks[item] = sinks.get(item, 0) + crafts[sp["recipe"]] * a
                sp.setdefault("from_bus", []).append(item)
    for item, per_s in list(sources.items()) + [(r["output"], r["rate"]) for r in out_rows if r["output"]]:
        if per_s > g.belt * 1.0001:
            warnings.append(f"lane {item}: {per_s:.1f}/s is {per_s / g.belt:.2f} belts (a lane is one belt, "
                            f"{g.belt:g}/s): needs {math.ceil(per_s / g.belt)} lanes, faster belts, or (for an "
                            f"intermediate) making it beside its consumer instead of putting it on the bus")
    # start-up: rows that can take a whole lane while their own output belts fill
    flow = {**sources, **(supply or {})}
    flow.update({r["output"]: r["rate"] for r in out_rows if r["output"]})
    for item, total in flow.items():
        taken, first = 0.0, []
        for k, row in enumerate(out_rows):
            if row["recipe"] is None or item not in row["inputs"].values():
                continue
            if taken >= min(total, g.belt) * 0.999:
                later = [r["recipe"] for r in out_rows[k:] if r["recipe"] and item in r["inputs"].values()]
                warnings.append(f"start-up on lane {item}: {', '.join(first)} can take all {total * 60:.0f}/min "
                                f"while they fill their output; {', '.join(later)} get nothing until those back up")
                break
            cap = per_machine(g, row["recipe"], row["machine"], row["inputs"])[0] * row["n"]
            taken += cap * dict(g.solids(row["recipe"]))[item]
            first.append(row["recipe"])
    sim = None
    if simulated:
        sim = simulate(g, out_rows, {**sources, **(supply or {})}, sinks=sinks, labs_as_sinks=True)
        for k, row in enumerate(out_rows):   # a row short of what the targets need, not just under capacity
            item = sim["short"].get(k)
            if row["recipe"] and item and item != "output" and sim["rate"][k] < crafts[row["recipe"]] * 0.98:
                warnings.append(f"row {k + 1} ({row['recipe']}) waits for {item}: makes "
                                f"{sim['rate'][k] / crafts[row['recipe']] * 100:.0f}% of what the targets need")
        warnings += [w for w in sim["warnings"] if "reach the end of its lane" in w]
    return {"rows": out_rows, "sources": sources, "special": special, "warnings": warnings,
            "sim": sim, "need": sol, "labs": labs, "game": g}


def bus_rows(targets, strict=True, **kw):
    """[(recipe, n, inputs, output, machine)] ready for `bus.row(r, n, ins, out, machine=m)`.
    strict: leave out rows that do not fit the current row shape (fluid inputs)."""
    res = rows(targets, simulated=False, **kw)
    return [(r["recipe"], r["n"], r["inputs"], r["output"], r["machine"])
            for r in res["rows"] if r["fits"] or not strict]


def _fluid_row_proposal(g, r):
    src = ", ".join(i if i == "water" else f"{i} from the oil block" for i, _ in g.fluid_inputs(r))
    return ("fluid row: turn the machines (dir=south) so the fluid input is the middle tile of the south "
            "side (where S2's inserter would stand: S2 stays empty), output on S1; a pipe-to-ground from that tile dives under S1/S2 and "
            "surfaces in the 3-tile gap below the band, where a pipe runs along the row "
            f"({src.replace('water', 'water from an offshore pump')})")


def _special(g, r, n, sol):
    cat = g.recipes[r]["categories"][0]
    m, count = sol["machines"][r]
    out = {"recipe": r, "machine": m, "exact": count, "n": math.ceil(count - 1e-6), "why": g.fit(r),
           "inputs": g.solids(r), "fluids": [i for i, _ in g.fluid_inputs(r)]}
    if cat == "smelting":
        if r in SOURCE_SMELT:
            p = "furnace line at the bus start (a source lane)"
        else:
            p = (f"furnace block beside the furnace line or off a bus tap ({' + '.join(i for i, _ in g.solids(r))} in), "
                 f"its product starts a source lane")
    elif cat in ("chemistry", "oil-processing"):
        p = "oil block next to the refineries; solid products leave on a belt that starts a source lane"
    elif cat == "rocket-building":
        p = "the silo at the north end of the bus: one tap each for " + ", ".join(i for i, _ in g.solids(r))
    elif r == "rocket-silo":
        p = ("one-off (1 craft): one assembler next to the silo, filled by builders from the depot chests "
             "(or hand-craft); concrete 1000 and steel 1000 are best made ahead into chests")
    elif len(g.solids(r)) > 3:
        p = ("direct insertion: put the maker of the lowest-rate input right beside this row and feed it "
             "machine-to-machine with one inserter, so the row takes only 3 belts")
        low = min(g.solids(r), key=lambda ia: ia[1] * n)
        p += f" (here: {low[0]})"
    else:
        p = "dedicated block"
    out["proposal"] = p
    return out


# ---------------------------------------------------------------- simulation

def simulate(g, rows_, supply, sinks=None, labs_as_sinks=False, lab_unit=None, seconds=3000, dt=0.1,
             depots=None, priority=(), one_side=False):
    """Run the rows on their lanes for `seconds` of game time and measure the last third.

    Each lane is a chain of belt segments, one splitter per tap. A splitter passes at most one
    belt's worth and splits it 50/50 between the row's branch and the rest of the lane; a side that
    is full (backed up) leaves its share to the other. A row crafts at its capacity (crafting speed
    and the inserters, see per_machine) while its input buffers hold enough and its output has
    room; its product goes onto its own lane. supply {item: items/s} feeds the source lanes;
    sinks {item: items/s} drain the end of a lane (an item with no consumer and no sink drains
    freely, as into a chest; otherwise the lane end is a dead end that backs up).
    depots {item: {"start": items/s, "end": items/s}} are the builders' chests while they are
    being emptied: "start" takes from the lane before its first tap, "end" past its last tap.
    priority: items whose last tap's splitter prefers the row's branch (Bus.finish).
    one_side: every lane carries items on one side of its belt only (half a belt), as the rows
    of Bus.row without both_sides lay them.
    Returns per-row capacity and measured rate (crafts/s; labs: units/s), lane flows, and why
    each row is held back.
    """
    sinks = dict(sinks or {})
    depots = depots or {}
    d_start = {i: d.get("start", 0) for i, d in depots.items() if d.get("start")}
    d_end = {i: d.get("end", 0) for i, d in depots.items() if d.get("end")}
    took = {i: 0.0 for i in depots}
    n_rows = len(rows_)
    caps, cons, prod = [], [], []
    for row in rows_:
        if row["machine"] == "lab":
            if labs_as_sinks:
                caps.append(0)
                cons.append({})
                prod.append({})
                continue
            unit = lab_unit(row) if lab_unit else 30.0
            caps.append(row["n"] * g.lab_speed / unit)
            cons.append({p: 1 for p in row["inputs"].values()})
            prod.append({})
            continue
        r = row["recipe"]
        per, why = per_machine(g, r, row["machine"], row["inputs"], out_slot(row["inputs"]) if row["output"] else None,
                               **row_options(row))
        row["limit"] = why
        caps.append(row["n"] * per)
        cons.append(row_inputs(g, row))
        prod.append({row["output"]: g.product(r, row["output"])} if row["output"] else {})
    consumers = {}
    for k in range(n_rows):
        for i in cons[k]:
            consumers.setdefault(i, []).append(k)
    items = list(dict.fromkeys(list(supply) + [i for p in prod for i in p] + list(consumers)))
    # Belt stretches hold far fewer items than the real 8 per tile so the run settles quickly;
    # the steady rates do not depend on it. Past the last tap a lane has no belt (Bus stops it
    # at the splitter) unless a sink takes it there, or nothing takes it at all (a chest).
    SEG = 16
    seg = {i: [0.0] * (len(consumers.get(i, [])) + 1) for i in items}
    endcap = {i: (0.0 if consumers.get(i) and i not in sinks and i not in d_end else SEG) for i in items}
    inbuf = [{i: 0.0 for i in cons[k]} for k in range(n_rows)]
    incap = [{i: max(2 * a, 4) * max(rows_[k]["n"], 1) for i, a in cons[k].items()} for k in range(n_rows)]
    outbuf = [0.0] * n_rows
    outcap = [max(rows_[k]["n"], 1) * 2 * max(list(prod[k].values()) + [1]) for k in range(n_rows)]
    step_belt = g.belt * dt * (0.5 if one_side else 1)
    steps = int(seconds / dt)
    window = steps // 3
    made = [0.0] * n_rows
    passed = {i: [0.0] * len(seg[i]) for i in items}   # items entering each tap's splitter (and the end)
    held = [dict() for _ in range(n_rows)]               # steps a row waited on an input / its output
    for step in range(steps):
        meas = step >= steps - window
        # lanes: from the end backwards, so an item moves one segment per step
        for i in items:
            chain = seg[i]
            taps = consumers.get(i, [])
            last = len(chain) - 1
            drain = sinks.get(i, 0) * dt if (i in sinks or taps) else step_belt
            if i in sinks or not taps:
                out = min(chain[last], drain)
                chain[last] -= out
                if meas:
                    passed[i][last] += out
            if i in d_end:
                out = min(chain[last], d_end[i] * dt)
                chain[last] -= out
                if meas:
                    took[i] += out
            if i in d_start:
                out = min(chain[0], d_start[i] * dt)
                chain[0] -= out
                if meas:
                    took[i] += out
            for j in range(last - 1, -1, -1):
                k = taps[j]
                x = min(chain[j], step_belt)
                if x <= 0:
                    continue
                room_b = incap[k][i] - inbuf[k][i]
                room_t = (endcap[i] if j + 1 == last else SEG) - chain[j + 1]
                hb = ht = x / 2
                if j + 1 == last and i in priority:
                    hb = min(x, room_b)
                    ht = x - hb
                if hb > room_b:
                    ht += hb - room_b
                    hb = room_b
                if ht > room_t:
                    extra = ht - room_t
                    ht = room_t
                    hb = min(room_b, hb + extra)
                inbuf[k][i] += hb
                chain[j + 1] += ht
                chain[j] -= hb + ht
                if meas:
                    passed[i][j] += hb + ht
        # sources
        for i, v in supply.items():
            seg[i][0] += max(0.0, min(min(v * dt, step_belt), SEG - seg[i][0]))
        # rows
        for k in range(n_rows):
            lim, why = caps[k] * dt, None
            for i, a in cons[k].items():
                if inbuf[k][i] / a < lim:
                    lim, why = inbuf[k][i] / a, i
            if prod[k]:
                item, per = next(iter(prod[k].items()))
                room = (outcap[k] - outbuf[k]) / per
                if room < lim:
                    lim, why = room, "output"
            for i, a in cons[k].items():
                inbuf[k][i] -= lim * a
            if prod[k]:
                outbuf[k] += lim * per
                put = min(outbuf[k], step_belt, SEG - seg[item][0])
                outbuf[k] -= put
                seg[item][0] += put
            if meas:
                made[k] += lim
                if why and lim < caps[k] * dt * 0.999:
                    held[k][why] = held[k].get(why, 0) + 1
    span = window * dt
    rate = [m / span for m in made]
    short = {}
    for k in range(n_rows):
        if held[k] and rate[k] < caps[k] * 0.98:
            short[k] = max(held[k], key=held[k].get)
    flows = {}
    for i in items:
        taps = consumers.get(i, [])
        maker = next((k for k in range(n_rows) if i in prod[k]), None)
        if maker is not None:
            flows.setdefault(i, []).append((maker, -1))
        for j, k in enumerate(taps):
            flows.setdefault(i, []).append((k, passed[i][j] / span))
    end = {i: passed[i][-1] / span if (i in sinks or not consumers.get(i)) else
           (0.0 if all(short.get(k) != i for k in consumers.get(i, [])) else 0.0) for i in items}
    backed = {i: seg[i][-1] >= SEG * 0.9 for i in items}
    warnings, bottlenecks = [], []
    for k in range(n_rows):
        out = next(iter(prod[k]), None)
        users_short = out is None or any(short.get(c) == out for c in consumers.get(out, [])) or (
            out in sinks and passed[out][-1] / span < sinks[out] * 0.98)
        if caps[k] and rate[k] >= caps[k] * 0.98 and users_short:
            bottlenecks.append(f"row {k + 1} {rows_[k]['recipe'] or 'labs'}: at full capacity"
                               + (f" and rows using {out} wait for it" if out else "")
                               + (f" ({rows_[k].get('limit')})" if rows_[k].get("limit") else ""))
    for i, v in supply.items():
        if any(short.get(k) == i for k in consumers.get(i, [])) and not backed[i]:
            bottlenecks.append(f"source lane {i}: {min(v, g.belt) * 60:.0f}/min is not enough")
        if v > g.belt + 1e-9:
            warnings.append(f"lane {i}: {v:.2f}/s offered but one belt carries {g.belt:g}/s")
    for k, i in short.items():
        if i != "output":
            warnings.append(f"row {k + 1} ({rows_[k]['recipe'] or 'labs'}) waits for {i}: runs at "
                            f"{rate[k] / max(caps[k], 1e-12) * 100:.0f}% of its capacity")
    for i, v in sinks.items():
        if i in passed and passed[i][-1] / span < v * 0.98:
            warnings.append(f"{i}: only {passed[i][-1] / span * 60:.1f}/min of the {v * 60:.1f}/min wanted reach the end of its lane")
    return {"caps": caps, "want": list(caps), "rate": rate, "push": rate, "cons": cons, "prod": prod,
            "flows": flows, "end": end, "short": short, "warnings": warnings, "bottlenecks": bottlenecks,
            "backed": backed, "depots": {i: v / span for i, v in took.items()}}


# ---------------------------------------------------------------- reading a plan

def read_plan(g, path, supply=None):
    """Rows of a factory plan (machines grouped per band, bus order south to north), with each
    tap's lane and slot recovered from the splitters, and the source lanes' supply from the
    iron-*/copper-* plans (drills and furnaces) unless given."""
    ents = json.loads(path.read_text(encoding="utf-8"))["entities"]
    bands = {}
    for e in ents:
        if e["item"].startswith("assembling-machine") or e["item"] == "lab":
            top = round(e["y"] - 1.5) - 3
            bands.setdefault(top, []).append(e)
    tops = sorted(bands, reverse=True)
    rows_ = []
    for top in tops:
        ms = bands[top]
        recipes = {e.get("recipe") for e in ms}
        rows_.append({"recipe": ms[0].get("recipe"), "n": len(ms), "machine": ms[0]["item"], "top": top,
                      "inputs": {}, "output": None, "mixed": len(recipes) > 1})
    # row options: a second near inserter where the far belt's would stand, other inserter items
    ins = {(round(e["x"] - 0.5), round(e["y"] - 0.5)): e["item"] for e in ents if e["item"].endswith("inserter")}
    for row in rows_:
        x0 = min(round(e["x"] - 1.5) for e in bands[row["top"]])
        slots = {"N1": ins.get((x0, row["top"] + 2)), "N2": ins.get((x0 + 1, row["top"] + 2)),
                 "S1": ins.get((x0, row["top"] + 6)), "S2": ins.get((x0 + 1, row["top"] + 6))}
        double = [s[0] + "1" for s in ("N2", "S2") if slots[s] and slots[s] != "long-handed-inserter"]
        near = next((slots[s] for s in ("N1", "S1") if slots[s] and slots[s] != "inserter"), None)
        if double:
            row["double"] = double
        if near:
            row["near"] = near
    # lanes: the first two are sources, then one per row with a product, in bus order
    lane_x = sorted({round(e["x"]) for e in ents if e["item"] == "splitter"})
    taps = []
    for e in ents:
        if e["item"] == "splitter":
            line = round(e["y"] - 0.5) - 1
            x = round(e["x"])
            for k, row in enumerate(rows_):
                off = line - row["top"]
                slot = {0: "N2", 1: "N1", 7: "S1", 8: "S2"}.get(off)
                if slot:
                    taps.append((x, k, slot))
                    break
    xs = sorted({x for x, _, _ in taps} | set(lane_x))
    producing = [k for k, r in enumerate(rows_) if r["machine"] != "lab"]
    n_src = len(xs) - len(producing)
    item_at = {}
    for x, k in zip(xs[n_src:], producing):
        r = rows_[k]["recipe"]
        item_at[x] = g.recipes[r]["products"][0][0]
        rows_[k]["output"] = item_at[x]
    for _ in range(10):  # source lanes: solve by elimination from what each row needs
        for k, row in enumerate(rows_):
            mine = [(x, s) for x, kk, s in taps if kk == k]
            need = ({i for i, _ in g.solids(row["recipe"])} if row["recipe"] else set())
            unknown = [(x, s) for x, s in mine if x not in item_at]
            rest = need - {item_at[x] for x, _ in mine if x in item_at}
            if len(unknown) == 1 and len(rest) == 1:
                item_at[unknown[0][0]] = rest.pop()
    for x, k, slot in taps:
        rows_[k]["inputs"][slot] = item_at.get(x, f"lane@{x}")
    notes = []
    sources = [item_at.get(x, f"lane@{x}") for x in xs[:n_src]]
    sup = dict(supply or {})
    for item in sources:
        if item in sup:
            continue
        sup[item], note = _plan_supply(g, item)
        notes.append(note)
    return rows_, sup, notes


def _plan_supply(g, item):
    from .layout import PLANS
    stem = item.split("-")[0]
    furn = drills = 0
    kinds = set()
    for p in PLANS.glob(f"{stem}-*.json"):
        for e in json.loads(p.read_text(encoding="utf-8"))["entities"]:
            if e["item"] in ("stone-furnace", "steel-furnace", "electric-furnace"):
                furn += g.ms[e["item"]]["speed"]
                kinds.add(e["item"])
            elif e["item"] == "electric-mining-drill":
                drills += 1
    if not furn:
        return 1e9, f"{item}: no {stem}-* plan with furnaces; assumed unlimited"
    r = g.recipes[item]
    plates = furn / r["seconds"] * g.product(item, item)
    ore = drills * g.ms["electric-mining-drill"]["speed"] * (1 + g.data["force"]["mining_productivity"])
    ore_item = r["ingredients"][0][0]
    s = min(plates, ore / r["ingredients"][0][1])
    return s, (f"{item}: plans/{stem}-*: {drills} drills = {ore * 60:.0f} {ore_item}/min, "
               f"furnaces ({'/'.join(sorted(kinds))}, speed sum {furn:g}) = {plates * 60:.0f}/min -> {s * 60:.0f}/min")


# ---------------------------------------------------------------- printing

def _m(x):
    return f"{x * 60:,.1f}"


def _rate(x):
    return f"{x * 60:,.2f}/min" if x * 60 >= 0.1 else f"{x * 3600:.2f}/h"


def print_need(g, targets):
    sol = solve(g, targets)
    labs = labs_for(g, targets)
    res = resources(g, sol, math.ceil(labs["labs"] - 1e-6) if labs else 0)
    print("targets: " + ", ".join(f"{i} {_rate(v)}" for i, v in targets.items()))
    print(f"machines: crafting {g.machine}, smelting {g.furnace}, oil {g.oil}; {g.belt_name} {g.belt:g}/s; "
          f"inserters {g.inserters} (near {g.ins_rate['N1']:.2f}/s, long {g.ins_rate['N2']:.2f}/s)")
    print(f"\n{'recipe':32s} {'machine':22s} {'crafts/min':>10s} {'exact':>7s} {'n':>4s} {'row n':>6s}  output/min")
    for r in sorted(sol["crafts"], key=lambda r: (g.machine_for(r), -sol["machines"][r][1])):
        m, c = sol["machines"][r]
        outs = ", ".join(f"{p} {_m(a * sol['crafts'][r])}" for p, a, *_ in g.recipes[r]["products"])
        row_n = ""
        if g.recipes[r]["categories"][0] in ROW_CATS and len(g.solids(r)) <= 3:
            cap = per_machine(g, r, m, choose_slots(g, r, m))[0]
            row_n = str(math.ceil(sol["crafts"][r] / cap - 1e-6))
        print(f"{r:32s} {m:22s} {_m(sol['crafts'][r]):>10s} {c:7.2f} {math.ceil(c - 1e-6):4d} {row_n:>6s}  {outs}")
    print("(n: crafting speed alone; row n: in a bus row, where the inserters also limit it)")
    tot = {}
    for r, (m, c) in sol["machines"].items():
        tot[m] = tot.get(m, [0, 0])
        tot[m][0] += c
        tot[m][1] += math.ceil(c - 1e-6)
    print("totals: " + ", ".join(f"{m} {a:.1f} ({b})" for m, (a, b) in tot.items()))
    print(f"\n{'item':28s} {'/s':>8s} {'/min':>9s} {'belts':>6s}")
    for i in sorted(sol["produced"], key=lambda i: -sol["produced"][i]):
        v = sol["produced"][i]
        belts = "" if i in g.fluids else f"{v / g.belt:6.2f}"
        print(f"{i:28s} {v:8.2f} {_m(v):>9s} {belts:>6s}")
    print("\nraw: " + ", ".join(f"{k} {v:.2f}/s ({_m(v)}/min)" for k, v in sorted(sol["raw"].items(), key=lambda kv: -kv[1])))
    print("electric mining drills: " + ", ".join(f"{k} {v:.1f}" for k, v in res["drills"].items())
          + f"; all coal (recipes + furnaces + boilers) {res['coal_total'] * 60:,.0f}/min = {res['coal_drills']:.1f} drills")
    if res["pumpjacks"]:
        print(f"crude oil {sol['raw'].get('crude-oil', 0):.1f}/s = {res['pumpjacks']:.1f} pumpjacks at 100% yield")
    furn = {r: c for r, (m, c) in sol["machines"].items() if m.endswith("furnace")}
    if furn:
        print("furnaces: " + ", ".join(f"{r} {c:.1f}" for r, c in furn.items())
              + f" = {sum(furn.values()):.1f} {g.furnace}; furnace coal {res['furnace_coal'] * 60:.0f}/min")
    print(f"power: {res['watts'] / 1e6:.2f} MW (" + ", ".join(f"{k} {v / 1e6:.2f}" for k, v in res["by"].items() if v)
          + f") = {res['engines']:.1f} steam engines, {res['boilers']:.1f} boilers, boiler coal {res['boiler_coal'] * 60:.0f}/min")
    if labs:
        w = labs["worst"]
        print(f"labs: {labs['labs']:.1f} for {_m(labs['units_per_s'])} units/min "
              f"(avg {labs['avg_seconds']:.1f} s/unit over {labs['techs']} remaining techs, {labs['units_left']:,} units)"
              + (f"; the slowest, {w[1]} ({w[2]:g} s/unit at {_m(w[3])}/min), needs {w[0]:.1f}" if w else ""))


def _row_line(row):
    r = f'"{row["recipe"]}"' if row["recipe"] else "None"
    ins = "{" + ", ".join(f'"{s}": "{i}"' for s, i in row["inputs"].items()) + "}"
    out = f', "{row["output"]}"' if row["output"] else ""
    m = f', machine="{row["machine"]}"'
    return f'bus.row({r}, {row["n"]}, {ins}{out}{m})'


def print_rows(res):
    g = res["game"]
    sim = res["sim"]
    print("sources (lanes the bus starts with):")
    for i, v in res["sources"].items():
        print(f"  {i:26s} {v:6.2f}/s  {_m(v):>8s}/min  {v / g.belt:.2f} belt")
    print("\nrows, south to north:")
    for k, row in enumerate(res["rows"]):
        flag = "" if row["fits"] else "   # DOES NOT FIT: " + (row["why"] or "")
        print(f"  {_row_line(row)}{flag}")
        if row["machine"] != "lab":
            print(f"      exact {row['exact']:.2f} (crafting speed alone {row['speed_only']:.2f}); "
                  f"limit: {row['limit']}; simulated {_m(sim['rate'][k] * g.product(row['recipe'], row['output']))}/min")
        if row.get("proposal"):
            print(f"      proposal: {row['proposal']}")
    if res["special"]:
        print("\nnot rows:")
        for s in res["special"]:
            print(f"  {s['recipe']:30s} {s['machine']:18s} {s['exact']:6.2f} ({s['n']})  {s['why']}")
            print(f"      -> {s['proposal']}")
    if res["labs"]:
        lb = res["labs"]
        w = lb["worst"]
        print(f"\nlabs: {lb['labs']:.2f} for {_m(lb['units_per_s'])} units/min at {lb['avg_seconds']:.1f} s/unit "
              f"(average of the {lb['techs']} remaining techs that use only these packs)"
              + (f"; the slowest, {w[1]}, would need {w[0]:.1f}" if w else ""))
    print("\nlane flow at each tap (items/s; belt {:g}/s):".format(g.belt))
    _print_flows(g, res["rows"], sim)
    if res["warnings"]:
        print("\nwarnings:")
        for w in res["warnings"]:
            print("  - " + w)


def _print_flows(g, rows_, sim):
    for item, pts in sim["flows"].items():
        parts = []
        for k, s in pts:
            if s < 0:
                continue
            name = rows_[k]["recipe"] or "labs"
            over = " OVER" if s > g.belt + 1e-9 else ""
            parts.append(f"{name}@{s:.2f}{over}")
        if parts:
            print(f"  {item:26s} " + " -> ".join(parts) + f" -> end {sim['end'].get(item, 0):.2f}")


def print_check(g, path, supply, targets=None):
    rows_, sup, notes = read_plan(g, path, supply)
    unit_cache = {}

    def lab_unit(row):
        packs = tuple(sorted(set(row["inputs"].values())))
        if packs not in unit_cache:
            unit_cache[packs] = g.unit_seconds(list(packs))
        return unit_cache[packs][0]

    sim = simulate(g, rows_, sup, lab_unit=lab_unit)
    print(f"plan {path}: {len(rows_)} rows; belt {g.belt:g}/s; inserters near {g.ins_rate['N1']:.2f}/s, "
          f"long {g.ins_rate['N2']:.2f}/s")
    print("supply: " + "; ".join(notes or [f"{k} {_m(v)}/min" for k, v in sup.items()]))
    print(f"\n{'#':>2s} {'row':26s} {'machine':21s} {'n':>3s} {'cap/min':>8s} {'real/min':>8s} {'use':>5s}  state")
    for k, row in enumerate(rows_):
        name = row["recipe"] or "labs (" + "+".join(SHORT.get(p, p) for p in row["inputs"].values()) + ")"
        cap, real = sim["caps"][k] * 60, sim["rate"][k] * 60
        if row["machine"] == "lab":
            unit = lab_unit(row)
            why = f"units/min at {unit:.1f} s/unit (remaining techs)"
        else:
            per = g.product(row["recipe"], row["output"])
            cap, real = cap * per, real * per
            why = row["limit"]
            speed = g.crafts_per_machine(row["recipe"], row["machine"]) * row["n"] * per * 60
            if speed > cap * 1.05:
                why = f"cap set by {why}; crafting speed alone {speed:.0f}/min"
        if real >= cap * 0.98:
            state = "FULL, " + why
        elif sim["short"].get(k) == "output":
            state = "output backs up (used downstream only this fast); " + why
        elif k in sim["short"]:
            state = f"WAITS for {sim['short'][k]}; " + why
        else:
            state = why
        ins = ", ".join(f"{s}={i}" for s, i in row["inputs"].items())
        print(f"{k + 1:2d} {name[:26]:26s} {row['machine']:21s} {row['n']:3d} {cap:8.1f} {real:8.1f} "
              f"{real / cap * 100 if cap else 0:4.0f}%  {state}  [{ins}]")
    print("\nlane flow at each tap (items/s, belt %g/s):" % g.belt)
    _print_flows(g, rows_, sim)
    labs = [k for k, r in enumerate(rows_) if r["machine"] == "lab"]
    if labs:
        units = sum(sim["rate"][k] for k in labs) * 60
        cap = sum(sim["caps"][k] for k in labs) * 60
        print(f"\nresearch: {units:.1f} units/min = "
              + ", ".join(f"{SHORT.get(p, p)} {units:.1f}/min" for p in rows_[labs[0]]["inputs"].values())
              + f" (the labs could do {cap:.1f})")
    if sim["bottlenecks"]:
        print("bottlenecks:")
        for b in sim["bottlenecks"]:
            print("  - " + b)
    if sim["warnings"]:
        print("held back:")
    for w in sim["warnings"]:
        print("  - " + w)
    if targets:
        machine = next((r["machine"] for r in rows_ if r["machine"] != "lab"), g.machine)
        res = rows(targets, machine=machine, furnace=g.furnace, oil=g.oil, inserters=g.inserters,
                   belt=g.belt_name, blob=g.blob, simulated=False)
        want = {r["recipe"]: r for r in res["rows"]}
        have = {}
        for r in rows_:
            have[r["recipe"]] = have.get(r["recipe"], 0) + r["n"]
        print(f"\nrow counts for " + ", ".join(f"{SHORT.get(i, i)} {v * 60:g}/min" for i, v in targets.items())
              + f" with {machine} (inserter-limited exact / speed-only exact):")
        for r in dict.fromkeys(list(have) + list(want)):
            w = want.get(r)
            if r is None:
                n = sum(x["n"] for x in res["rows"] if x["recipe"] is None)
                print(f"  {'labs':28s} plan {have.get(r, 0):3d}  needed {n:3d}  ({res['labs']['labs']:.2f})")
                continue
            line = f"  {r:28s} plan {have.get(r, 0):3d}  needed {w['n'] if w else 0:3d}"
            if w:
                line += f"  ({w['exact']:.2f} / {w['speed_only']:.2f})"
            d = (w["n"] if w else 0) - have.get(r, 0)
            print(line + ("" if not d else f"  {'+' if d > 0 else ''}{d}"))
        print("  sources needed: " + ", ".join(f"{i} {v * 60:.0f}/min" for i, v in res["sources"].items()))
    return rows_, sim


# ---------------------------------------------------------------- base.factory()

def factory_rows():
    """The rows of base.factory() as row dicts (FACTORY_ROWS there, with the machines players
    added by hand), with the depot stacks, and the chests on the plate lanes."""
    from . import base
    out = []
    for recipe, n, inputs, stock, options in base.factory_rows():
        row = {"recipe": recipe, "n": n, "inputs": dict(inputs), "output": recipe, "stock": stock,
               "machine": options.get("machine", "assembling-machine-1")}
        row.update({k: v for k, v in options.items() if k in ("double", "both_sides", "near", "far", "feeder")})
        out.append(row)
    return out, dict(base.PLATE_DEPOTS)


def _best_option(g, row, near=None):
    """The row's capacity per machine with a second inserter wherever the far belt is free."""
    double = [s for s in ("N1", "S1") if s[0] + "2" not in row["inputs"]
              and (s in row["inputs"] or s == out_slot(row["inputs"]))]
    return per_machine(g, row["recipe"], row["machine"], row["inputs"], double=double, near=near)[0], double


def print_factory(g, targets, supply=None):
    """The sizing table of base.factory(): what each row delivers with its inserters, what the
    targets need, and the research rate with the builders' depots full, emptied at the lane
    start (the first design), past the last tap, and behind the last row (as planned)."""
    rows_, plate_depots = factory_rows()
    sol = solve(g, targets)
    crafts = sol["crafts"]
    fast = g.recipes.get("fast-inserter", {}).get("enabled")
    print("targets: " + ", ".join(f"{SHORT.get(i, i)} {v * 60:g}/min" for i, v in targets.items()))
    print(f"inserters: hand size {g.stack} (stack bonus {g.stack - 1}); inserter {g.ins_rate['N1'] * 60:.1f} items/min, "
          f"long-handed {g.ins_rate['N2'] * 60:.1f}; fast-inserter "
          f"{60 * 60 * g.data['inserters']['fast-inserter']['rotation'] * g.stack:.0f} ({'researched' if fast else 'not researched'}); "
          f"a belt side carries {g.belt * 30:.0f}/min")
    # what the builders can take: one inserter per depot chest
    depot_rate = g.ins_rate["N1"]
    depots = {r["output"]: depot_rate for r in rows_ if r["recipe"] and r.get("stock")}
    depots.update({i: depot_rate * k for i, k in plate_depots.items()})
    # demand per product: the targets alone (whatever makes them, also rows of other stages),
    # and with every depot being emptied as well
    extra = dict(targets)
    for i, v in depots.items():
        extra[i] = extra.get(i, 0) + v
    need, worst = sol["produced"], solve(g, extra)["produced"]
    print(f"\n{'row':24s} {'n':>3s} {'1 machine':>10s} {'row max':>8s} {'science':>8s} {'n':>3s} {'+depots':>8s} {'n':>3s} "
          f"{'n, 2 ins':>8s} {'n, fast':>8s}  limited by")
    for row in rows_:
        if not row["recipe"]:
            continue
        r, per = row["recipe"], g.product(row["recipe"], row["output"])
        cap, why = per_machine(g, r, row["machine"], row["inputs"], **row_options(row))
        cap2, double = _best_option(g, row)
        capf = per_machine(g, r, row["machine"], row["inputs"], near="fast-inserter", **{k: v for k, v in row_options(row).items() if k != "near"})[0]
        cnt = lambda d, c: math.ceil(d.get(row["output"], 0) / per / c - 1e-6)
        two = f"{cnt(need, cap2)}/{cnt(worst, cap2)}" if cap2 > cap * 1.01 else "-"
        fst = f"{cnt(need, capf)}/{cnt(worst, capf)}" if capf > cap * 1.01 else "-"
        print(f"{r:24s} {row['n']:3d} {cap * per * 60:8.1f}/m {row['n'] * cap * per * 60:8.1f} {need.get(row['output'], 0) * 60:8.1f} "
              f"{cnt(need, cap):3d} {worst.get(row['output'], 0) * 60:8.1f} {cnt(worst, cap):3d} {two:>8s} {fst:>8s}  {why}")
        if row["n"] * cap * per > g.belt / 2 * (2 if row.get("both_sides") else 1) + 1e-9:
            print(f"{'':24s}     the row can make more than one belt side carries: both_sides=True or a second row")
    print("(per minute. science: what the targets need; +depots: with every builders' chest being emptied at one\n"
          " inserter each; n: machines for that; 2 ins / fast: machines for science/+depots with a second inserter on\n"
          " the near belts (double=...) or fast inserters there (near=\"fast-inserter\"))")
    for item in plate_depots:
        print(f"{item:24s} science {need.get(item, 0) * 60:6.1f}/min, with the depots {worst.get(item, 0) * 60:6.1f}/min")
    packs = [p for p in PACKS if targets.get(p)]
    avg, left = g.unit_seconds(packs)
    slow = max([sec for _, _, sec, _ in left] or [avg])
    n_labs = sum(r["n"] for r in rows_ if r["machine"] == "lab")
    units = max(targets[p] for p in packs) * 60
    print(f"labs: {n_labs}; one lab does {60 * g.lab_speed / slow:.1f} units/min on the slowest remaining techs ({slow:g} s a unit), "
          f"{60 * g.lab_speed / avg:.1f} on average ({avg:.1f} s): {units:g}/min need {math.ceil(units * slow / 60 / g.lab_speed - 1e-6)} "
          f"and {math.ceil(units * avg / 60 / g.lab_speed - 1e-6)}")
    # the research rate, simulated
    sup = dict(supply or {})
    notes = []
    for item in plate_depots:
        if item not in sup:
            sup[item], note = _plan_supply(g, item)
            notes.append(note)
    print("\nsupply: " + "; ".join(notes or [f"{k} {_m(v)}/min" for k, v in sup.items()]))
    scenarios = [
        ("depots full (nobody builds)", {}, ()),
        ("depots emptied, at the lane start (first design)", {i: {"start": v} for i, v in depots.items()}, ()),
        ("depots emptied, beside the lane past the last tap", {i: {"end": v} for i, v in depots.items()}, ()),
        ("depots emptied, behind the last row (as planned)", {i: {"end": v} for i, v in depots.items()}, tuple(depots)),
    ]
    labs = [k for k, r in enumerate(rows_) if r["machine"] == "lab"]
    print(f"\nresearch (units/min, labs at {slow:g} s a unit), packs and what the depots get per minute:")
    for name, dep, prio in scenarios:
        sim = simulate(g, [dict(r) for r in rows_], sup, lab_unit=lambda row: slow, depots=dep, priority=prio, one_side=True)
        made = {r["output"]: sim["rate"][k] * g.product(r["recipe"], r["output"]) * 60 for k, r in enumerate(rows_) if r["recipe"]}
        got = ", ".join(f"{SHORT.get(i, i).replace('electronic-circuit', 'circuit')} {v * 60:.0f}" for i, v in sim["depots"].items())
        print(f"  {name:52s} {sum(sim['rate'][k] for k in labs) * 60:5.1f}   "
              + ", ".join(f"{SHORT.get(p, p)} {made.get(p, 0):.1f}" for p in packs) + (f"   depots: {got}" if got else ""))
        short = [f"{rows_[k]['recipe']} waits for {i}" for k, i in sim["short"].items() if i != "output" and rows_[k]["recipe"]]
        if short:
            print(f"  {'':52s} " + "; ".join(short))
    print("(emptied: the builders take from every chest as fast as its inserter fills it, the worst case. Behind\n"
          " the last row = depot=\"tail\", or depot=\"end\" with a priority splitter: the rows pick first.)")


def _opts(args):
    opts = {"machine": "assembling-machine-2", "furnace": "stone", "oil": "auto", "inserters": "basic", "belt": "transport-belt",
            "offline": False, "supply": None, "target": []}
    rest, i = [], 0
    while i < len(args):
        a = args[i]
        if a in ("--machine", "--furnace", "--oil", "--inserters", "--belt"):
            opts[a[2:]] = args[i + 1]
            i += 2
            continue
        if a == "--supply":
            opts["supply"] = opts["supply"] or {}
            name, _, rate = args[i + 1].partition("=")
            opts["supply"][ALIAS.get(name, name)] = parse_rate(rate)
            i += 2
            continue
        if a == "--target":
            opts["target"].append(args[i + 1])
            i += 2
            continue
        if a == "--offline":
            opts["offline"] = True
        else:
            rest.append(a)
        i += 1
    return opts, rest


def main():
    args = sys.argv[1:]
    cmd = args[0] if args else ""
    if cmd not in ("need", "rows", "check", "fetch", "factory"):
        sys.exit(__doc__)
    if cmd == "fetch":
        blob = fetch()
        print(f"cached {len(blob['data']['recipes'])} recipes, {len(blob['tree']['techs'])} techs -> {CACHE}")
        return
    opts, rest = _opts(args[1:])
    blob = load(opts["offline"])
    print(f"(game data {blob['fetched']}, tick {blob['data']['tick']})")
    gk = {k: opts[k] for k in ("machine", "furnace", "oil", "inserters", "belt")}
    if cmd == "factory":
        gk["machine"] = "assembling-machine-1"
        print_factory(Game(blob, **gk), parse_targets(rest or ["red=30", "green=30"]), opts["supply"])
    elif cmd == "need":
        print_need(Game(blob, **gk), parse_targets(rest))
    elif cmd == "rows":
        print_rows(rows(parse_targets(rest), supply=opts["supply"], blob=blob, **gk))
    else:
        path = ROOT / next((r for r in rest if r.endswith(".json")), "plans/factory.json")
        targets = parse_targets(opts["target"]) if opts["target"] else None
        print_check(Game(blob, **gk), path, opts["supply"], targets)
