"""Research plan to the rocket launch, read from the live game, and a research-queue keeper.

  bin/techplan plan          mandatory technologies by stage, pack totals, triggers, optional picks
  bin/techplan queue         top the research queue up from the plan (idempotent; safe every minute)
  bin/techplan status        one line: current research, progress, queue, mandatory techs left
  bin/techplan cost          raw materials for the rocket silo + its rocket parts, and for the remaining science
  bin/techplan rates [SPM]   factory needed to make every pack at SPM per minute (default 60)
  bin/techplan military      military packs: stock, the survival techs, when each is due by the evolution forecast,
                             and the packs/min that meets every deadline

Priority (user, 2026-12-19): survival (gated on military packs, below), then what speeds the
factory's growth now (mining productivity, inserter capacity, robots, electric furnaces), then the
robot and mining techs of the purple/yellow stage, then the rocket path, then nuclear (TIERS). Research runs one technology at a time and a technology whose packs no lab holds stops all
research, so a technology that needs military packs is queued only when the military packs made
and not yet used cover its whole military cost; then it goes to the head of the queue (the
interrupted research keeps its progress). The threshold is the technology's own cost, not a number.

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
    # survival (docs/roadmap.md "Research order"): gun turrets with piercing rounds, then lasers
    "physical-projectile-damage-3": (True, "+20% bullet damage and +20% turret attack: big biter (8 flat armour) 3 -> 7 per piercing bullet"),
    "weapon-shooting-speed-3": (True, "+20% gun turret fire rate"),
    "physical-projectile-damage-4": (True, "+20%/+20%: 11 per piercing bullet on a big biter; red, green and military only"),
    "weapon-shooting-speed-4": (True, "+30% fire rate; red, green and military only"),
    "physical-projectile-damage-5": (True, "+20%/+20%: 16 per piercing bullet on a big biter (evolution 0.5)"),
    "weapon-shooting-speed-5": (True, "+30% fire rate"),
    "laser": (True, "prerequisite of laser turrets"),
    "laser-turret": (True, "turrets that need power, not ammo: no magazine hauling to 250 turrets"),
    "laser-weapons-damage-1": (True, "+20% laser damage"),
    "laser-weapons-damage-2": (True, "+20% laser damage"),
    "laser-shooting-speed-1": (True, "+10% laser fire rate"),
    "laser-shooting-speed-2": (True, "+20% laser fire rate"),
    "military-3": (True, "poison capsules: 20 s of damage over an area, stacking; the wiki's answer to worms before a turret strike (100)"),
    "heavy-armor": (True, "heavy armour, physical 6/30%: small biters barely hurt the assault workers (light armour: 3/20%); cheap"),
    "flamethrower": (True, "one flamethrower turret among the gun turrets of a bastion multiplies it (wiki タレット: damage over time, armour does not stop it)"),
    "artillery": (True, "the only weapon that out-ranges big worms (38): the nest 20-40 tiles off the base's north edge takes turrets and robots every few minutes and bin/assault has no mode for it (2026-12-21)"),
    # inserters (the rows are limited by single inserters, bin/doctor); red and green only
    "bulk-inserter": (True, "prerequisite of inserter-capacity-bonus; bulk inserters for chest and furnace lines"),
    "inserter-capacity-bonus-1": (True, "bulk inserters +1 item; prerequisite of -2"),
    "inserter-capacity-bonus-2": (True, "every non-bulk inserter carries 2 items a swing: up to twice a row's input"),
    # robots
    "worker-robots-speed-2": (True, "+35% robot speed"),
    "worker-robots-storage-1": (True, "robots carry 2 items: half the trips"),
    "logistic-robotics": (True, "logistic robots, roboports' logistic network, requester chests later"),
    "worker-robots-speed-3": (True, "+45% robot speed (yellow)"),
    "worker-robots-speed-4": (True, "+55% robot speed (yellow)"),
    "worker-robots-storage-2": (True, "3 items a trip (purple)"),
    "worker-robots-storage-3": (True, "4 items a trip (yellow)"),
    "logistic-system": (True, "requester and buffer chests (yellow)"),
    # mining
    "mining-productivity-3": (True, "+10% ore from every drill (purple and yellow)"),
}

# The research order by the user's priority. A tech in no tier is the rocket path (tier "rocket").
# Within "survival" the list order is the order; elsewhere the stage and cost decide.
TIERS = {
    "survival": ["heavy-armor", "physical-projectile-damage-3", "physical-projectile-damage-4", "weapon-shooting-speed-3", "weapon-shooting-speed-4", "military-3", "flamethrower", "laser", "laser-turret", "physical-projectile-damage-5", "weapon-shooting-speed-5", "laser-weapons-damage-1", "laser-shooting-speed-1", "laser-weapons-damage-2", "laser-shooting-speed-2",
                 # a nest of 13 spawners and 12 worms stands 20-40 tiles off the base's north edge (-45,-300): big worms
                 # out-range gun turrets, lasers and the tank's machine gun (bin/assault plan: mode none), 2026-12-21
                 "artillery"],
    # the user (2026-12-19): growing the factory comes before research; these speed growth now
    "growth": ["mining-productivity-2", "bulk-inserter", "inserter-capacity-bonus-1", "inserter-capacity-bonus-2",
               "advanced-material-processing-2", "worker-robots-speed-2", "worker-robots-storage-1",
               "logistic-robotics"],
    "robots": ["worker-robots-speed-3", "worker-robots-storage-2", "worker-robots-speed-4",
               "worker-robots-storage-3", "logistic-system"],
    "mining": ["mining-productivity-3"],
    "rocket": [],
    # power is 13% used (5 of 40 MW): nuclear after the rocket path
    "later": ["uranium-mining", "uranium-processing", "nuclear-power"],
}
TIER_RANK = {name: k for k, name in enumerate(TIERS)}
# Evolution at which each survival tech should be done (agent/threat.py STEPS: 0.4 medium
# spitters, 0.5 big biters). The forecast turns these into deadlines (bin/techplan military).
DUE = {"physical-projectile-damage-3": 0.4, "weapon-shooting-speed-3": 0.4,
       "physical-projectile-damage-4": 0.4, "weapon-shooting-speed-4": 0.4,
       "physical-projectile-damage-5": 0.5, "weapon-shooting-speed-5": 0.5,
       "laser": 0.5, "laser-turret": 0.5}
MIL = "military-science-pack"


def tier_of(name):
    for tier, names in TIERS.items():
        if name in names:
            return tier
    return "rocket"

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
    data.setdefault("current", None)  # nil when nothing is researched
    data.setdefault("progress", 0.0)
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

        self.tier = self._tiers(wanted)

        def key(n):
            t = self.techs[n]
            tier = self.tier[n]
            rank = TIERS[tier].index(n) if n in TIERS[tier] else -1
            g = 0 if n in self.optional and self.optional[n][0] else gate.get(n, 99)
            return (TIER_RANK[tier], rank, self.stage(n), g,
                    t["count"] * t["seconds"] * max(1, len(t["ingredients"])), n)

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

    def _tiers(self, wanted):
        """Each wanted tech's tier; a prerequisite that is not on the rocket path takes the most
        urgent tier of what needs it (laser goes with laser-turret)."""
        tier = {n: tier_of(n) for n in wanted}
        for n in wanted:
            for a in self._closure([n]):
                if a in tier and a not in self.mandatory and TIER_RANK[tier_of(n)] < TIER_RANK[tier[a]]:
                    tier[a] = tier_of(n)
        return tier

    def military_cost(self, n, progress=0.0):
        t = self.techs[n]
        return t["ingredients"].get(MIL, 0) * t["count"] * (1 - progress)

    def ready(self, n, before):
        """Can n be researched once `before` (a list) is done: prerequisites researched or in
        `before`, its packs unlocked, not a trigger tech."""
        t = self.techs[n]
        if t["researched"] or t["trigger"] or not t["enabled"]:
            return False
        if not all(self.techs[p]["researched"] or p in before for p in t["prerequisites"]):
            return False
        return all(not self.pack_tech.get(pk) or self.techs[self.pack_tech[pk]]["researched"]
                   for pk in t["ingredients"])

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

    print("\n== Order (survival > robots > mining > rocket > later; military techs wait for their packs: "
          "bin/techplan military)")
    step = 0
    for tier in TIERS:
        names = [n for n in plan.order if plan.tier[n] == tier]
        if not names:
            continue
        print(f"\n-- {tier}: {_fmt_packs(plan.pack_totals(names))}")
        for n in names:
            step += 1
            t = techs[n]
            tag = f"  [{plan.tier[n]}]" + ("" if n in plan.mandatory else " [optional]")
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

STOCK_LUA = ("local s=game.forces.player.get_item_production_statistics(game.surfaces[1]) "
             "rcon.print(s.get_input_count('%s')..' '..s.get_output_count('%s'))") % (MIL, MIL)


def fetch_stock():
    """Military packs made and not yet used (on belts, in chests and in labs): one O(1) read."""
    made, used = rcon.lua(STOCK_LUA).split()
    return max(0, int(float(made)) - int(float(used)))


PACKS_LUA = ("local s=game.forces.player.get_item_production_statistics(game.surfaces[1]) local o={} "
             "for _,n in ipairs(helpers.json_to_table('%s')) do o[#o+1]=n..'='..(s.get_input_count(n)-s.get_output_count(n)) end "
             "rcon.print(table.concat(o,' '))")


def fetch_packs():
    """The science packs made and not yet used (on belts, in chests, in labs), military aside:
    one O(1) read of the production statistics."""
    names = [p for p in PACKS if p != MIL]
    out = rcon.lua(PACKS_LUA % json.dumps(names))
    return {k for k, v in (kv.split("=") for kv in out.split()) if float(v) > 0}


LABS_LUA = ("local o={} for _,l in pairs(game.surfaces[1].find_entities_filtered{area={{-600,-600},{600,600}},type='lab'}) do "
            "local t={} for _,it in pairs(l.get_inventory(defines.inventory.lab_input).get_contents()) do t[#t+1]=it.name end "
            "o[table.concat(t,',')]=true end for k in pairs(o) do rcon.print(k) end")


def fetch_labs():
    """The pack sets the labs hold, one per distinct set (a bounded area around the base).
    A tech can be researched only when one lab holds all its packs (2026-12-20: military-3
    wants red, green, blue and military; the cell's labs hold red/green/blue and the military
    labs red/green/military, so 112 labs stood with military-3 at the head)."""
    out = rcon.lua(LABS_LUA, timeout=30)
    return [set(line.split(",")) for line in out.splitlines() if line.strip()]


# Researched when nothing on the plan can be (its packs are not made yet), in this order.
FILLER = ["heavy-armor", "laser", "laser-turret", "research-speed-3", "inserter-capacity-bonus-3",
          "efficiency-module", "explosives", "stronger-explosives-1", "laser-weapons-damage-1",
          "laser-shooting-speed-1", "electric-energy-distribution-2"]


def plan_queue(plan, live, stock, progress=0.0, size=QUEUE_SIZE, packs=None, labs=None):
    """The research queue we want, from the live one (head = current research) and the military
    packs in stock. Pure: returns (queue, added).

    - a tech that needs military packs is taken only when the stock covers its whole military
      cost (the stock is spent in order, so two need the sum); taken, it goes to the head;
    - the current research stays first otherwise (switching loses nothing, but we do not churn);
      a current tech that needs military packs and has none left moves behind the next one;
    - everything else in plan order; techs in the live queue that the plan does not know
      (queued by hand or by another tool) keep their place after ours;
    - packs (a set, when given): the packs other than military that exist. A tech that needs
      another one is left out, the current research too: one tech whose packs no lab holds stops
      all research (2026-12-20: worker-robots-storage-2 wanted purple, none was made, 112 labs
      stood for 30 min)."""
    if packs is not None:
        def lacks(n):
            t = plan.techs.get(n)
            if not t:
                return False
            if any(p != MIL and p not in packs for p in t["ingredients"]):
                return True
            # labs: the pack sets the labs hold; no lab holds all of this tech's packs
            return bool(labs) and not any(set(t["ingredients"]) <= held for held in labs)
        live = [n for n in live if not lacks(n)]
    else:
        def lacks(n):
            return False
    cur = live[0] if live else None
    left = stock
    chosen = []
    if cur in plan.techs and plan.military_cost(cur) and stock <= 0:
        demote = cur
    else:
        demote = None
        if cur in plan.techs and plan.military_cost(cur):
            chosen.append(cur)                      # under way: finish it with what comes
            left -= plan.military_cost(cur, progress)
    blocked = False                                 # military techs are taken strictly in order
    for n in plan.order:
        if n in chosen or n == demote or lacks(n):
            continue
        need = plan.military_cost(n)
        if not need and plan.tier.get(n) == "survival":
            continue            # laser and the like: only as the prerequisite of a military tech (below)
        pre = [a for a in plan.techs[n]["prerequisites"] if not plan.techs[a]["researched"] and a not in chosen
               and plan.tier.get(a) == "survival" and not plan.military_cost(a) and plan.ready(a, chosen)]
        if not plan.ready(n, chosen + pre):
            continue
        if need:
            if blocked or need > left:
                blocked = True
                continue
            left -= need
            chosen += pre
        chosen.append(n)
    # the military techs go first, each behind its own prerequisites that are not researched yet
    head = []
    for n in chosen:
        if plan.military_cost(n):
            pre = plan._closure([n])
            head += [a for a in chosen if a in pre and a not in head]
    rest = [n for n in chosen if n not in head]
    if cur in rest:
        rest.remove(cur)
        rest.insert(0, cur)
    foreign = [n for n in live if n not in plan.order and n != demote and n not in head]
    if cur in foreign:
        foreign.remove(cur)
        rest.insert(0, cur)
    queue = head + rest[:1] + foreign + rest[1:]
    if demote:
        queue.insert(min(1, len(queue)), demote)
    if packs is not None and len(queue) < size:
        # Labs never stand idle while the next packs are missing (2026-12-20: purple and yellow
        # not made yet, the queue ran empty and 112 labs stood): what the made packs can research,
        # survival first, then the rest of the plan's useful picks.
        others = sorted((m for m in plan.techs if m not in FILLER and m not in plan.order),
                        key=lambda m: plan.techs[m]["count"] * len(plan.techs[m]["ingredients"]))
        for n in FILLER + [m for m in plan.order if m not in FILLER] + others:
            if len(queue) >= size:
                break
            if n in queue or n not in plan.techs or lacks(n) or plan.military_cost(n):
                continue
            if plan.ready(n, queue):
                queue.append(n)
        if not queue:
            # Nothing else is researchable: the next military tech even though the stock does
            # not cover it all; the labs take the packs as they come (2026-12-20: 207 military
            # packs in stock, shooting-speed-3 wanted 300, the queue stood empty, 95 labs idle).
            for n in plan.order + others:
                if n in plan.techs and plan.military_cost(n) and not lacks(n) and plan.ready(n, queue):
                    queue.append(n)
                    break
    queue = queue[:size]
    return queue, [n for n in queue if n not in live]


def fill_queue(tree, stock=None):
    """Make the live research queue the one plan_queue wants (one small RCON write, only when it
    differs). Returns (added, live queue)."""
    plan = Plan(tree)
    if stock is None:
        stock = fetch_stock()
    live = list(tree["queue"])
    try:
        packs = fetch_packs()
    except Exception:          # noqa: BLE001 - without the read the queue is planned as before
        packs = None
    try:
        labs = fetch_labs()
    except Exception:          # noqa: BLE001 - without the read every lab is taken to hold all
        labs = None
    queue, added = plan_queue(plan, live, stock, tree.get("progress") or 0.0, packs=packs, labs=labs)
    if queue == live or (live and not queue):
        # never write an empty queue over a standing one: when the labs run dry for a moment no
        # lab holds a full set, every technology "lacks" its packs and the queue was emptied
        # about once a minute (2026-12-21: 2 of 112 labs working, "research queued" every pass)
        return [], live
    names = ",".join(json.dumps(n) for n in queue)
    out = rcon.lua(
        "local f=game.forces.player "
        f"f.research_queue={{{names}}} "
        "local q={} for _,t in pairs(f.research_queue) do q[#q+1]=t.name end "
        "rcon.print(table.concat(q,','))")
    now = [n for n in out.strip().split(",") if n]
    return [n for n in added if n in now], now


def status_line(tree, stock=None):
    plan = Plan(tree)
    if stock is None:
        stock = fetch_stock()
    left = plan.remaining()
    cur = tree["current"]
    head = f"{cur} {tree['progress'] * 100:.0f}%" if cur else "nothing researching"
    rest = [q for q in tree["queue"] if q != cur]
    return (f"{head} | queue: {', '.join(rest) or '-'} | mandatory left: {len(left)}/{len(plan.mandatory)}"
            f" ({_fmt_packs(plan.packs_left())}) | military packs in stock {stock}")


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


def forecast(history):
    """(evolution now, hours to each evolution value) from threat.json rows [tick, evo, ...]:
    d(evo)/dt = k (1 - evo), k measured over the last hour or more."""
    if len(history) < 2:
        return None, None
    tick, evo = history[-1][:2]
    hour = 216000
    old = [h for h in history if h[0] <= tick - hour] or history[:1]
    t0, e0 = old[-1][:2]
    if tick <= t0 or evo <= e0:
        return evo, None
    k = math.log((1 - e0) / (1 - evo)) / ((tick - t0) / hour)
    return evo, (lambda at: 0.0 if at <= evo else math.log((1 - evo) / (1 - at)) / k)


def military_needs(plan, evo, hours_to):
    """[(tech, military units, due evolution, hours left, cumulative units, packs/min needed)]
    for the survival techs not yet researched, in the order they will be researched."""
    rows, cum, need = [], 0.0, 0.0
    for n in [n for n in plan.order if plan.military_cost(n)]:
        cost = plan.military_cost(n)
        cum += cost
        due = DUE.get(n)
        h = hours_to(due) if (due and hours_to) else None
        if h is not None:
            need = max(need, cum / max(h * 60, 1))
        rows.append((n, cost, due, h, cum, need))
    return rows


def print_military(tree):
    from .paths import RUNTIME
    plan = Plan(tree)
    stock = fetch_stock()
    try:
        history = json.loads((RUNTIME / "threat.json").read_text())
    except (OSError, ValueError):
        history = []
    evo, hours_to = forecast(history)
    print(f"military packs in stock (made - used): {stock}; evolution {evo if evo is None else round(evo, 3)}"
          + (f", forecast from the last hour of bin/threat" if hours_to else ", no forecast (bin/threat has no history)"))
    print(f"{'tech':30s} {'military':>8s} {'due evo':>7s} {'hours':>6s} {'cumul':>7s} {'packs/min':>9s}")
    for n, cost, due, h, cum, need in military_needs(plan, evo, hours_to):
        print(f"{n:30s} {cost:8.0f} {due if due else '':>7} {'' if h is None else f'{h:6.1f}':>6s} {cum:7.0f} "
              f"{need:9.1f}")
    print("packs/min = what meets every deadline above if production started now; "
          "a tech is queued when the stock covers its military cost")


def main():
    args = sys.argv[1:]
    cmd = args[0] if args else ""
    if cmd not in ("plan", "queue", "status", "cost", "rates", "military"):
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
    elif cmd == "military":
        print_military(tree)
    elif cmd == "rates":
        print_rates(tree, float(args[1]) if len(args) > 1 else 60)
