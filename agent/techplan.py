"""Research plan to the rocket launch, read from the live game, and a research-queue keeper.

  bin/techplan plan          mandatory technologies by stage, pack totals, triggers, optional picks
  bin/techplan queue         top the research queue up from the plan (idempotent; safe every minute)
  bin/techplan status        one line: current research, progress, queue, mandatory techs left
  bin/techplan cost          raw materials for the rocket silo + its rocket parts, and for the remaining science
  bin/techplan rates [SPM]   factory needed to make every pack at SPM per minute (default 60)

Everything (tech tree, recipes, machine speeds, the win condition) is read from the running game.
"""
import json
import math
import sys

from . import rcon
from .paths import LUA

QUEUE_SIZE = 7
PACKS = ["automation-science-pack", "logistic-science-pack", "military-science-pack",
         "chemical-science-pack", "production-science-pack", "utility-science-pack",
         "space-science-pack"]
SHORT = {"automation-science-pack": "red", "logistic-science-pack": "green",
         "military-science-pack": "military", "chemical-science-pack": "blue",
         "production-science-pack": "purple", "utility-science-pack": "yellow",
         "space-science-pack": "space"}

# Not needed for the rocket, but worth their cost here. auto=True: `queue` adds them too.
OPTIONAL = {
    "electric-mining-drill": (True, "2x a burner drill's speed and no coal hauling; every ore patch is built from these"),
    "military-2": (True, "piercing rounds (cheap, 20 units): turret ammo that holds as pollution wakes the 200 nearby nests"),
    "toolbelt": (True, "+10 inventory slots for every character on the force: workers carry more per hauling trip"),
    "steel-axe": (False, "faster hand mining for every character (workers hand-mine); trigger: smelt 50 steel in furnaces"),
    "stone-wall": (True, "walls in front of turrets at nests and the oil field"),
    "physical-projectile-damage-1": (True, "+10% turret damage; take it when biters start attacking"),
    "weapon-shooting-speed-1": (True, "+10% gun speed; same trigger as above"),
    "repair-pack": (True, "lets workers repair turrets and walls instead of rebuilding them"),
    "fast-inserter": (True, "single inserters limit every bus row (bin/doctor); also fast enough for steel furnaces and electric-furnace lines"),
    "mining-productivity-1": (True, "+10% ore from every drill; pays back on the ~100k+ ore the rocket needs"),
    "research-speed-1": (True, "+20% lab speed; only if labs, not packs, are the bottleneck"),
    "landfill": (True, "lets plans cross water and shore; cheap (50 units)"),
    "automated-rail-transportation": (True, "trains for the outposts the megabase needs (docs/rail.md)"),
    "gate": (True, "walls that workers and trains pass"),
    "research-speed-2": (True, "+30% lab speed"),
    "worker-robots-speed-1": (True, "+35% robot speed, 50 blue units"),
    "uranium-mining": (True, "nuclear is the megabase's power (docs/power2.md)"),
    "nuclear-power": (True, "480 MW per 2x2 block; steam ends at about 60 MW"),
    "circuit-network": (True, "the light-oil cracker pump of rocket-crack is switched by wire (docs/rocket.md)"),
    "mining-productivity-2": (True, "+10% more from every drill and pumpjack without draining the wells faster (docs/oil2.md); blue-stage"),
    "military-science-pack": (True, "30 units: late2-military carries the space science lane to the new labs and does not build with its recipe locked (docs/roadmap.md)"),
    "construction-robotics": (True, "blue-stage; robots build blueprints with one command instead of worker walk-and-place"),
}

LEAVES = {"iron-ore", "copper-ore", "stone", "coal", "crude-oil", "water"}
OIL_FLUIDS = ("heavy-oil", "light-oil", "petroleum-gas")
RECIPE_OVERRIDE = {"solid-fuel": "solid-fuel-from-light-oil"}
MACHINE_FOR = {"crafting": "assembling-machine-2", "advanced-crafting": "assembling-machine-2",
               "crafting-with-fluid": "assembling-machine-2", "smelting": "stone-furnace",
               "chemistry": "chemical-plant", "oil-processing": "oil-refinery",
               "rocket-building": "rocket-silo"}


def _list(x):
    return x if isinstance(x, list) else []  # an empty Lua table arrives as {}


def _lua_json(name):
    out = rcon.lua((LUA / "observe" / name).read_text(), timeout=60)
    return json.loads(out)


def fetch_tree():
    data = _lua_json("techtree.lua")
    for t in data["techs"].values():
        for key in ("prerequisites", "unlocks", "modifiers"):
            t[key] = _list(t[key])
        t.setdefault("trigger", None)  # nil fields are dropped from the JSON
        if not isinstance(t["ingredients"], dict):
            t["ingredients"] = {}
    data["queue"] = _list(data["queue"])
    return data


def fetch_recipes():
    data = _lua_json("recipes.lua")
    for r in data["recipes"].values():
        r["ingredients"] = _list(r["ingredients"])
        r["products"] = _list(r["products"])
    return data


# ---------------------------------------------------------------- the plan

def pack_level(pack):
    return PACKS.index(pack) if pack in PACKS else len(PACKS)


class Plan:
    def __init__(self, tree):
        self.tree = tree
        self.techs = tree["techs"]
        win = tree["win"]
        part = win["rocket_part_recipe"]
        self.rocket_tech = next(n for n, t in self.techs.items() if part in t["unlocks"])
        self.mandatory = self._closure([self.rocket_tech])
        self.optional = {n: v for n, v in OPTIONAL.items()
                         if n in self.techs and n not in self.mandatory}
        # which tech unlocks each science pack recipe
        self.pack_tech = {p: n for n, t in self.techs.items() for p in t["unlocks"] if p in PACKS}
        self._stage = {}
        self.order = self._order()

    def _closure(self, roots):
        seen, stack = set(), list(roots)
        while stack:
            n = stack.pop()
            if n not in seen:
                seen.add(n)
                stack.extend(self.techs[n]["prerequisites"])
        return seen

    def stage(self, name):
        """Stage = the highest science pack the tech needs (trigger techs: their prerequisites')."""
        if name not in self._stage:
            t = self.techs[name]
            if t["trigger"]:
                self._stage[name] = max([self.stage(p) for p in t["prerequisites"]] or [0])
            else:
                self._stage[name] = max([pack_level(p) for p in t["ingredients"]] or [0])
        return self._stage[name]

    def _gateway_level(self):
        """For each tech, the lowest pack level it opens (directly or as an ancestor)."""
        level = {}
        for pack, tech in self.pack_tech.items():
            if tech in self.mandatory:
                for anc in self._closure([tech]):
                    level[anc] = min(level.get(anc, 99), pack_level(pack))
        return level

    def _order(self):
        """Topological order: lower stage first, then techs that open the next pack, then cheap ones."""
        gate = self._gateway_level()
        wanted = set(self.mandatory) | {n for n, (auto, _) in self.optional.items() if auto}
        wanted = {n for n in wanted if not self.techs[n]["researched"]}
        for n in list(wanted):  # an auto optional tech drags its own missing prerequisites in
            wanted |= {a for a in self._closure([n]) if not self.techs[a]["researched"]}

        early = self._closure(["construction-robotics"])   # robots first in their stage (docs/robots.md)

        def key(n):
            t = self.techs[n]
            g = -1 if n in early else 0 if n in self.optional and self.optional[n][0] else gate.get(n, 99)
            return (self.stage(n), g, t["count"] * t["seconds"] * max(1, len(t["ingredients"])), n)

        done = {n for n, t in self.techs.items() if t["researched"]}
        order, left = [], set(wanted)
        while left:
            ready = [n for n in left if all(p in done for p in self.techs[n]["prerequisites"])]
            if not ready:
                raise RuntimeError(f"cycle or unreachable prerequisites in {sorted(left)}")
            n = min(ready, key=key)
            order.append(n)
            done.add(n)
            left.remove(n)
        return order

    def pack_totals(self, names):
        totals = {}
        for n in names:
            t = self.techs[n]
            for p, a in t["ingredients"].items():
                totals[p] = totals.get(p, 0) + a * t["count"]
        return totals

    def remaining(self):
        return [n for n in self.order if n in self.mandatory]

    def packs_left(self):
        """Packs still to consume for the mandatory set, net of the current research's progress."""
        totals = self.pack_totals(self.remaining())
        cur = self.tree["current"]
        if cur in self.mandatory:
            t = self.techs[cur]
            for p, a in t["ingredients"].items():
                totals[p] -= round(a * t["count"] * self.tree["progress"])
        return totals

    def queueable(self, n, queue):
        """Prerequisites researched or already queued, packs already unlocked, not a trigger tech."""
        t = self.techs[n]
        if t["researched"] or t["trigger"] or not t["enabled"] or n in queue:
            return False
        for p in t["prerequisites"]:
            if not (self.techs[p]["researched"] or p in queue):
                return False
        for pack in t["ingredients"]:
            unlock = self.pack_tech.get(pack)
            if unlock and not self.techs[unlock]["researched"]:
                return False
        return True


def _fmt_packs(totals):
    return ", ".join(f"{SHORT.get(p, p)} {totals[p]:,}" for p in sorted(totals, key=pack_level))


def _trigger_text(trig):
    kind = trig.get("type")
    if kind == "craft-item":
        item = trig["item"]["name"] if isinstance(trig["item"], dict) else trig["item"]
        return f"craft {trig.get('count', 1)} {item}"
    if kind == "mine-entity":
        return "mine " + "/".join(_list(trig.get("entities")) or [str(trig.get("entity"))])
    if kind == "send-item-to-orbit":
        return f"launch {trig['item']['name'] if isinstance(trig['item'], dict) else trig['item']}"
    return json.dumps(trig)


def print_plan(tree):
    plan = Plan(tree)
    techs, win = plan.techs, tree["win"]
    print("== Win condition (read from the game)")
    script = ("silo_script: any rocket launch wins" if win["silo_script"] and not win["space_age"]
              else "space_finish_script: reach the victory location" if win["space_finish_script"]
              else "no victory script found")
    print(f"  base {win['base_version']}, space-age={win['space_age']}, {script}, "
          f"no_victory={win.get('no_victory')}")
    print(f"  rocket = {win['rocket_parts_required']} x {win['rocket_part_recipe']} in a rocket-silo; "
          f"unlocked by '{plan.rocket_tech}' (a satellite is not needed to win)")

    mand = sorted(plan.mandatory, key=lambda n: plan.order.index(n) if n in plan.order else -1)
    done = [n for n in mand if techs[n]["researched"]]
    left = plan.remaining()
    print(f"\n== Mandatory: {len(plan.mandatory)} technologies "
          f"({len(done)} researched, {len(left)} to go)")
    print(f"  packs for all mandatory: {_fmt_packs(plan.pack_totals(plan.mandatory))}")
    print(f"  packs still to make:     {_fmt_packs(plan.packs_left())}")

    stages = {}
    for n in plan.order:
        stages.setdefault(plan.stage(n), []).append(n)
    step = 0
    for s in sorted(stages):
        names = stages[s]
        label = "+".join(SHORT[p] for p in PACKS[:s + 1] if p != "military-science-pack")
        print(f"\n-- Stage {label}: {_fmt_packs(plan.pack_totals([n for n in names if n in plan.mandatory]))}")
        for n in names:
            step += 1
            t = techs[n]
            tag = "" if n in plan.mandatory else "  [optional, auto-queued]"
            if t["trigger"]:
                what = f"TRIGGER: {_trigger_text(t['trigger'])}"
            else:
                what = f"{t['count']} x {t['seconds']:g}s [{'/'.join(SHORT[p] for p in t['ingredients'])}]"
            unlocks = ", ".join(t["unlocks"][:6]) or ", ".join(t["modifiers"][:3])
            print(f"  {step:2d}. {n:32s} {what:42s} -> {unlocks}{tag}")

    trig = [n for n in plan.mandatory if techs[n]["trigger"]]
    print("\n== Trigger technologies on the path (cannot be queued; a script worker crafting does not count)")
    for n in sorted(trig, key=lambda n: (plan.stage(n), n)):
        print(f"  {n:28s} {'done' if techs[n]['researched'] else 'TODO':5s} {_trigger_text(techs[n]['trigger'])}")

    print("\n== Optional, worth their cost (not part of the mandatory count)")
    for n, (auto, why) in plan.optional.items():
        t = techs[n]
        state = "done" if t["researched"] else ("queued" if n in tree["queue"] else "")
        cost = (f"TRIGGER {_trigger_text(t['trigger'])}" if t["trigger"]
                else f"{t['count']} x [{'/'.join(SHORT[p] for p in t['ingredients'])}]")
        print(f"  {n:30s} {cost:28s} {'auto ' if auto else '     '}{state:6s} {why}")


# ---------------------------------------------------------------- the queue

def fill_queue(tree):
    plan = Plan(tree)
    queue = list(tree["queue"])
    added = []
    for n in plan.order:
        if len(queue) >= QUEUE_SIZE:
            break
        if plan.queueable(n, queue):
            queue.append(n)
            added.append(n)
    if not added:
        return [], tree["queue"]
    names = ",".join(f'"{n}"' for n in added)
    out = rcon.lua(
        "local f=game.forces.player local r={} "
        f"for _,n in ipairs({{{names}}}) do r[#r+1]=n..'='..tostring(f.add_research(n)) end "
        "local q={} for _,t in pairs(f.research_queue) do q[#q+1]=t.name end "
        "rcon.print(table.concat(r,' ')..'|'..table.concat(q,','))")
    results, _, live = out.strip().partition("|")
    ok = [r.split("=")[0] for r in results.split() if r.endswith("=true")]
    return ok, live.split(",") if live else []


def status_line(tree):
    plan = Plan(tree)
    left = plan.remaining()
    cur = tree["current"]
    head = f"{cur} {tree['progress'] * 100:.0f}%" if cur else "nothing researching"
    rest = [q for q in tree["queue"] if q != cur]
    return (f"{head} | queue: {', '.join(rest) or '-'} | mandatory left: {len(left)}/{len(plan.mandatory)}"
            f" ({_fmt_packs(plan.packs_left())})")


# ---------------------------------------------------------------- costs and rates

class Calc:
    def __init__(self, data, techs=None):
        self.recipes = data["recipes"]
        self.data = data
        self.by_product = {}
        for name, r in self.recipes.items():
            for prod, _ in r["products"]:
                self.by_product.setdefault(prod, []).append(name)

    def recipe_for(self, item):
        if item in RECIPE_OVERRIDE:
            return RECIPE_OVERRIDE[item]
        if item in self.recipes and not self.recipes[item]["hidden"]:
            return item
        cands = [n for n in self.by_product.get(item, []) if not self.recipes[n]["hidden"]
                 and len(self.recipes[n]["products"]) == 1 and "barrel" not in n]
        return cands[0] if cands else None

    def expand(self, demand):
        """Expand item demand to raw resources. Returns (raw, crafts per recipe)."""
        need = dict(demand)
        raw, crafts, fluids = {}, {}, {}
        # repeated passes over a work list; the recipe graph is a DAG so this terminates
        while need:
            item, amount = need.popitem()
            if amount <= 0:
                continue
            if item in OIL_FLUIDS:
                fluids[item] = fluids.get(item, 0) + amount
                continue
            recipe = None if item in LEAVES else self.recipe_for(item)
            if recipe is None:
                raw[item] = raw.get(item, 0) + amount
                continue
            r = self.recipes[recipe]
            per = sum(a for p, a in r["products"] if p == item)
            n = amount / per
            crafts[recipe] = crafts.get(recipe, 0) + n
            for ing, a in r["ingredients"]:
                need[ing] = need.get(ing, 0) + a * n
        if fluids:
            self._oil(fluids, raw, crafts)
        return raw, crafts

    def _oil(self, fluids, raw, crafts):
        """Advanced oil processing + cracking: fewest refinery runs that cover heavy/light/petroleum."""
        def ingredient(r, name):
            return sum(a for i, a in self.recipes[r]["ingredients"] if i == name)

        def product(r, name):
            return sum(a for p, a in self.recipes[r]["products"] if p == name)

        aop, hc, lc = "advanced-oil-processing", "heavy-oil-cracking", "light-oil-cracking"
        H, L, P = (fluids.get(f, 0) for f in OIL_FLUIDS)

        def plan(n):
            heavy_spare = product(aop, "heavy-oil") * n - H
            if heavy_spare < 0:
                return None
            hcr = heavy_spare / ingredient(hc, "heavy-oil")
            light_spare = product(aop, "light-oil") * n + product(hc, "light-oil") * hcr - L
            if light_spare < 0:
                return None
            lcr = light_spare / ingredient(lc, "light-oil")
            if product(aop, "petroleum-gas") * n + product(lc, "petroleum-gas") * lcr < P:
                return None
            return hcr, lcr

        lo, hi = 0.0, 1.0
        while plan(hi) is None:
            hi *= 2
        for _ in range(60):
            mid = (lo + hi) / 2
            lo, hi = (lo, mid) if plan(mid) else (mid, hi)
        hcr, lcr = plan(hi)
        for r, n in ((aop, hi), (hc, hcr), (lc, lcr)):
            crafts[r] = crafts.get(r, 0) + n
            for i, a in self.recipes[r]["ingredients"]:
                if i not in OIL_FLUIDS:  # cracking feeds are internal to the oil block
                    raw[i] = raw.get(i, 0) + a * n

    def machines(self, crafts_per_min):
        """Machines (and their power) to run the given crafts per minute."""
        ms = self.data["machines"]
        out, watts, coal = {}, 0.0, 0.0
        for recipe, n in crafts_per_min.items():
            r = self.recipes[recipe]
            m = MACHINE_FOR.get(r["categories"][0], "assembling-machine-2")
            count = n * r["seconds"] / 60 / ms[m]["speed"]
            out.setdefault(m, {})[recipe] = count
            if m == "stone-furnace":
                coal += count * ms[m]["watts"] / self.data["coal_joules"] * 60
            else:
                watts += count * ms[m]["watts"]
        return out, watts, coal


def _fmt_raw(raw):
    order = ["iron-ore", "copper-ore", "stone", "coal", "crude-oil", "water"]
    keys = order + sorted(k for k in raw if k not in order)
    return ", ".join(f"{k} {raw[k]:,.0f}" for k in keys if raw.get(k))


def print_cost(tree):
    data = fetch_recipes()
    calc = Calc(data)
    plan = Plan(tree)
    win = tree["win"]
    rows = [("rocket-silo x1", {"rocket-silo": 1}),
            (f"{win['rocket_part_recipe']} x{win['rocket_parts_required']}",
             {win["rocket_part_recipe"]: win["rocket_parts_required"]})]
    total = {}
    for label, demand in rows:
        raw, crafts = calc.expand(demand)
        print(f"{label:22s} {_fmt_raw(raw)}")
        for k, v in raw.items():
            total[k] = total.get(k, 0) + v
    print(f"{'silo + rocket':22s} {_fmt_raw(total)}")
    packs = plan.packs_left()
    raw, _ = calc.expand(packs)
    print(f"{'remaining science':22s} {_fmt_raw(raw)}")
    for k, v in raw.items():
        total[k] = total.get(k, 0) + v
    print(f"{'grand total':22s} {_fmt_raw(total)}")
    # every recipe on the way must be unlocked by the mandatory set (or be enabled already)
    _, crafts = calc.expand({**packs, "rocket-silo": 1, win["rocket_part_recipe"]: 1})
    unlocked = {r for n in plan.mandatory for r in plan.techs[n]["unlocks"]}
    missing = [r for r in crafts if not data["recipes"][r]["enabled"] and r not in unlocked]
    print("recipe check: " + ("every recipe used is unlocked by the mandatory set"
                              if not missing else "NOT unlocked by the mandatory set: " + ", ".join(missing)))


def print_rates(tree, spm):
    data = fetch_recipes()
    calc = Calc(data)
    plan = Plan(tree)
    packs = [p for p in PACKS if p in plan.pack_totals(plan.mandatory)]
    ms = data["machines"]
    print(f"Factory for {spm:g} of each science pack per minute "
          f"(assembling-machine-2, stone furnaces, chemical plants, advanced oil processing; no modules)")
    grand_raw, grand_watts, grand_coal = {}, 0.0, 0.0
    for pack in packs:
        raw, crafts = calc.expand({pack: spm})
        mach, watts, coal = calc.machines(crafts)
        grand_watts += watts
        grand_coal += coal
        for k, v in raw.items():
            grand_raw[k] = grand_raw.get(k, 0) + v
        print(f"\n-- {pack} @ {spm:g}/min: raw/min {_fmt_raw(raw)}")
        for m, rs in mach.items():
            parts = ", ".join(f"{r} {c:.1f}" for r, c in sorted(rs.items(), key=lambda x: -x[1]))
            print(f"   {m}: {sum(rs.values()):.1f}  ({parts})")
        print(f"   electric {watts / 1e6:.2f} MW, furnace coal {coal:.1f}/min")
    drill_rate = 60 * ms["electric-mining-drill"]["speed"] / data["mining"]["iron-ore"]
    drills = sum(v for k, v in grand_raw.items() if k in data["mining"]) / drill_rate
    grand_watts += drills * ms["electric-mining-drill"]["watts"]
    units = sum(plan.techs[n]["count"] for n in plan.remaining())
    lab_seconds = sum(plan.techs[n]["count"] * plan.techs[n]["seconds"] for n in plan.remaining())
    labs = spm / 60 * (lab_seconds / max(units, 1)) / ms["lab"]["speed"]
    grand_watts += labs * ms["lab"]["watts"]
    print(f"\n== All packs: raw/min {_fmt_raw(grand_raw)}")
    print(f"   crude oil {grand_raw.get('crude-oil', 0) / 60:.1f}/s; electric mining drills ~{drills:.0f}; "
          f"labs ~{labs:.0f} (avg {lab_seconds / max(units, 1):.0f}s per unit)")
    print(f"   power ~{grand_watts / 1e6:.1f} MW = {grand_watts / data['steam_engine_watts']:.0f} steam engines "
          f"(+ boiler coal {grand_watts / data['coal_joules'] * 60:.0f}/min), furnace coal {grand_coal:.0f}/min")
    print(f"   remaining mandatory research: {units:,} units -> {units / spm:.0f} min of lab time at {spm:g} units/min")


def main():
    args = sys.argv[1:]
    cmd = args[0] if args else ""
    if cmd not in ("plan", "queue", "status", "cost", "rates"):
        sys.exit(__doc__)
    tree = fetch_tree()
    if cmd == "plan":
        print_plan(tree)
    elif cmd == "queue":
        added, live = fill_queue(tree)
        print(f"added: {', '.join(added) or 'nothing'} | queue: {', '.join(live)}")
    elif cmd == "status":
        print(status_line(tree))
    elif cmd == "cost":
        print_cost(tree)
    elif cmd == "rates":
        print_rates(tree, float(args[1]) if len(args) > 1 else 60)
