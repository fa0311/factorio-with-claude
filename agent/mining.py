"""Mining stages after iron-1 / coal-1 / copper-1: more drills on the home patches, the
furnaces their ore goes to, a stone mine with brick furnaces, generated from code.

  bin/mining                  list the stages
  bin/mining STAGE [-q]       generate plans/STAGE.json, print a picture and the bill
  bin/mining all              generate every stage in order
  bin/mining ore              ore left on the home patches: under which plan's drills, and free

Geography (docs/mining.md): the iron furnace line (y = -30..-24) puts its plates on the south
lane of the plate belt at y = -24 only (its inserters drop from the north). A second line of
furnaces south of that belt, dropping from the south, fills the north lane: same belt, same
bus lane, twice the plates. Those furnaces take ore and coal from one belt with ore on one
lane and coal on the other (each lane side-loaded at the head), so one inserter feeds each
furnace and the row is five tiles deep (y = -23..-19). The copper line gets the same.

Stages:
  mine-iron-3    16 drills on the iron rows -17..-9, 24 furnaces south of the iron plate belt
  mine-copper-2  drills on the copper rows -68..-60, 18 furnaces south of the copper plate belt
  mine-stone-1   8 drills on the stone patch west of the iron, 4 brick furnaces, two depot chests
  mine-iron-4    drills on the iron rows 1..9, joining the iron-1 belt from behind

There is no coal stage: the free coal of the home patch went to power-4's drills; what is
left lies between other plans' belts or mixed with copper (docs/mining.md, coal).
"""
import math
import sys

from .layout import Plan

PLATE_Y = -24        # the plate belt of the furnace line (iron flows east, copper west)
COAL_BELT_Y = -30    # the coal belt along the top of the furnace line, flowing west
COAL_BRANCH_X = 53   # coal-1's branch to the power plant, flowing south


def stage(name, fn, **options):
    """A plan that keeps off the ground of every other plan."""
    return Plan(name, fn.__doc__, **options)


def furnaces_south(p, xs, plate_y=PLATE_Y, poles=True):
    """Stone furnaces packed two tiles apart south of a plate belt at row plate_y:

        plate_y      plate belt (exists): the output inserters drop onto its north lane
        plate_y+1    output inserter per furnace (the furnace line's poles reach this row)
        plate_y+2,3  furnaces
        plate_y+4    input inserter per furnace, a pole after every second furnace
        plate_y+5    the mixed belt: ore on its south lane, coal on its north lane

    The mixed belt is laid by the caller (it has to cross things)."""
    for i, fx in enumerate(xs):
        p.add("stone-furnace", fx, plate_y + 2)
        p.add("inserter", fx, plate_y + 1, drop="north")
        p.add("inserter", fx, plate_y + 4, drop="north")
        if poles and i % 2 == 0:
            p.add("small-electric-pole", fx + 1, plate_y + 4)


def mine_iron_3():
    """16 drills on the iron rows -17..-9 and 24 furnaces south of the iron plate belt; their
    plates take the belt's empty north lane (bus iron lane 450 -> 900/min)."""
    p = stage("mine-iron-3", mine_iron_3)
    belt_y = PLATE_Y + 5
    # The furnaces, west of the ore trunk (x = -25) and east of it. The defence-3 ammo line
    # comes north at x = -28..-27; the mixed belt dives under it and the trunk.
    p.phase = 0
    # (-36,-22) is an old gun turret: that furnace moves to the east end.
    west = [x for x in range(-56, -29, 2) if x != -36]
    east = list(range(-24, -3, 2))
    furnaces_south(p, west + east)
    p.belt([(-59, belt_y), (-30, belt_y)])
    p.add("underground-belt", -29, belt_y, dir="east", ug="input")
    p.add("underground-belt", -24, belt_y, dir="east", ug="output")
    p.belt([(-23, belt_y), (-3, belt_y)])
    # Coal: an inserter takes it off the end of the furnace line's coal belt (-56,-30) onto a
    # feeder that side-loads the north lane of the mixed belt.
    p.add("inserter", -57, COAL_BELT_Y, drop="west")
    p.belt([(-58, COAL_BELT_Y), (-58, belt_y - 1)])
    # Ore: the band's belt side-loads the south lane.
    p.phase = 1
    # Belt on row -13: two free rows (-9, -8) stay between these drills and iron-1's, where
    # a builder can stand.
    drills, end = p.mine_band("iron-ore", -13, -66, -36, flow="west")
    p.route((end[0] - 1, -13), (-57, belt_y + 1), last="north")
    p.wire((-59, -5), (-60, -14))        # iron-1's band poles -> this band
    p.wire((-53, -14), (-55, belt_y - 1))  # this band -> the furnace poles
    p.drills = drills
    return p


def mine_copper_2():
    """Drills on the copper rows -68..-60 and 18 furnaces south of the copper plate belt; their
    plates take the belt's empty north lane (bus copper lane 225 -> 560/min)."""
    p = stage("mine-copper-2", mine_copper_2)
    belt_y = PLATE_Y + 5
    p.phase = 0
    # The copper plate belt flows west from x = 42; ten more tiles at its head.
    p.belt([(52, PLATE_Y), (43, PLATE_Y)])
    xs = list(range(13, 48, 2))
    furnaces_south(p, xs)
    p.add("small-electric-pole", 46, PLATE_Y + 1)   # output inserters east of the line's poles
    # The mixed belt starts at x = 51 (power-5 has a pole at (52,-19)): coal side-loads its
    # north lane at x = 50, ore its south lane at x = 49.
    p.belt([(51, belt_y), (13, belt_y)])
    # Coal off coal-1's branch to the power plant (x = 53, flowing south).
    p.add("inserter", COAL_BRANCH_X - 1, belt_y - 2, drop="west")
    p.belt([(51, belt_y - 2), (50, belt_y - 2), (50, belt_y - 1)])
    p.wire((xs[-2] + 1, belt_y - 1), (COAL_BRANCH_X - 1, belt_y - 3))
    p.phase = 1
    # Three units (x 48..67): the turrets at x 45..46 and 75..76 and the oil plan's coal belt
    # at x = 47 leave no way out of a longer band.
    drills, end = p.mine_band("copper-ore", -64, 48, 70, flow="east")
    p.route((end[0] + 1, -64), (49, belt_y + 1), last="north")
    p.add("small-electric-pole", 51, -60)  # the band's west pole would stand on that coal belt
    p.wire((56, -56), (54, -65))         # copper-1's band poles -> this band
    p.drills = drills
    return p


STONE_DEPOT = (-56, 16)
BRICK_DEPOT = (-58, 11)


def mine_stone_1():
    """8 drills on the stone patch, a stone depot chest for builders (furnaces, walls) and
    4 brick furnaces with a brick depot chest; their coal comes by belt (stone-link)."""
    # The coal-2 upgrade stands on the furnaces (steel in place of stone) and stone-link puts its
    # splitter into the stone belt: neither is in the way of this plan's own pieces.
    from .layout import PLANS
    p = Plan("mine-stone-1", mine_stone_1.__doc__,
             reserve=[q.stem for q in PLANS.glob("*.json") if not q.stem.startswith("coal-2") and q.stem != "stone-link"])
    belt_y = 16
    p.phase = 0
    drills, end = p.mine_band("stone", belt_y, -96, -76, flow="east")
    # Under the defence-4 ammo line (x = -73) and east past the brick furnaces to the depot.
    p.belt([(end[0] + 1, belt_y), (-75, belt_y)])
    # stone-link's tap: the band's belt at x = -78 is a splitter (half the stone north to
    # brick-1; agent/links.py STONE_TAP and PATCHES write the same into this file).
    i = p.tiles[(-78, belt_y)]
    p.entities[i] = {"item": "splitter", "x": -77.5, "y": float(belt_y), "dir": "east"}
    p.tiles[(-78, belt_y - 1)] = i
    p.add("underground-belt", -74, belt_y, dir="east", ug="input")
    p.add("underground-belt", -72, belt_y, dir="east", ug="output")
    p.belt([(-71, belt_y), (STONE_DEPOT[0] - 2, belt_y)])
    p.add("inserter", STONE_DEPOT[0] - 1, belt_y, drop="east")
    p.add("iron-chest", *STONE_DEPOT, bar=8)
    p.add("small-electric-pole", STONE_DEPOT[0] - 1, belt_y - 1)
    # Brick furnaces north of the stone belt (stone by inserter, coal by long-handed inserter
    # from a coal belt south of it), bricks out north onto a belt to their depot.
    p.phase = 1
    for ux in (-70, -65):
        for fx in (ux, ux + 2):
            p.add("stone-furnace", fx, belt_y - 3)
            p.add("inserter", fx, belt_y - 1, drop="north")
            p.add("long-handed-inserter", fx + 1, belt_y - 1, drop="north")
            p.add("inserter", fx, belt_y - 4, drop="north")
        p.add("small-electric-pole", ux + 4, belt_y - 1)
        p.add("small-electric-pole", ux + 4, belt_y - 4)
    p.add("small-electric-pole", -71, belt_y - 1)
    p.belt([(-70, belt_y - 5), (BRICK_DEPOT[0] - 2, belt_y - 5)])
    p.add("inserter", BRICK_DEPOT[0] - 1, belt_y - 5, drop="east")
    p.add("iron-chest", *BRICK_DEPOT)
    # The coal belt: stone-link brings coal by belt from mine-iron-3's coal column and turns
    # into its head (-70,17) from the south. No chest: nothing is carried in by hand.
    p.belt([(-70, belt_y + 1), (-61, belt_y + 1)])
    p.phase = 2
    p.wire((-71, belt_y - 1), (end[0] - 5, belt_y - 1))   # brick furnaces -> the band
    # -> iron-1's band poles, west of the iron rows 0..8 (mine-iron-4 drills them)
    p.wire((-71, belt_y - 4), (-69, 7))
    p.wire((-69, 7), (-69, -2))
    p.wire((-69, -2), (-66, -5))
    p.drills = drills
    return p


def mine_iron_4():
    """Drills on the iron rows 0..8; their belt joins iron-1's belt from behind, so iron-1's
    24 furnaces stay fed while its own drills run dry."""
    p = stage("mine-iron-4", mine_iron_4)
    # Belt on row 5: rows 0..1 stay free between these drills and iron-1's for builders.
    drills, end = p.mine_band("iron-ore", 5, -67, -38, flow="west")
    p.route((end[0] - 1, 5), (-66, -4), last="east")
    p.wire((end[0] - 1, 4), (-66, -5))
    p.drills = drills
    return p


STAGES = {"mine-iron-3": mine_iron_3, "mine-copper-2": mine_copper_2, "mine-stone-1": mine_stone_1,
          "mine-iron-4": mine_iron_4}

DEPOTS = [{"item": "stone", "chest": [STONE_DEPOT[0] + 0.5, STONE_DEPOT[1] + 0.5],
           "stand": [STONE_DEPOT[0] + 0.5, STONE_DEPOT[1] + 2.5]},
          {"item": "stone-brick", "chest": [BRICK_DEPOT[0] + 0.5, BRICK_DEPOT[1] + 0.5],
           "stand": [BRICK_DEPOT[0] + 0.5, BRICK_DEPOT[1] - 1.5]}]


def ore_report():
    """Ore left on the home patches: under the drills of which plan, and not under any."""
    import json
    from .layout import PLANS
    from .world import World
    w = World()
    claim = {}
    for path in sorted(PLANS.glob("*.json")):
        for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
            if e["item"] == "electric-mining-drill":
                x, y = int(e["x"] - 1.5), int(e["y"] - 1.5)
                for i in range(-1, 4):
                    for j in range(-1, 4):
                        claim.setdefault((x + i, y + j), path.stem)
    total = {}
    for (x, y), (name, amount) in w.ore.items():
        if abs(x) <= 120 and abs(y) <= 120 and name != "crude-oil":
            k = (name, claim.get((x, y), "-"))
            total[k] = total.get(k, 0) + amount
    for (name, plan), amount in sorted(total.items()):
        print(f"{name:12} {plan:16} {amount:9,}")


# --- dry drills -------------------------------------------------------------------------------
#
# A drill whose ore runs out stands on an empty tile doing nothing, and its patch neighbours
# still have most of theirs. `relocate` finds them with bounded reads (one per cluster of a
# plan's drills), takes them out of their plan file and scraps them; the drills go back into
# the return chests and the next mine (bin/expand, mining stages) builds with them.

# A drill is dry when the ore under it is below this share of its fair share of the plan's ore
# (the plan's ore under its drills divided by its drills): it stops while its neighbours still
# have nine tenths of theirs, so moving it costs little and frees a drill for a fresh patch. A share, not a count, so it holds on a small patch as on a large one.
DRY_SHARE = 0.1
CLUSTER = 64          # drills of one plan are read in boxes no larger than this (bounded calls)
# Plans of no other live generator whose dry drills relocate takes too (the coordinator's word,
# 2026-12-19). Plans of bin/expand, bin/outposts and the rest only with --all or by name.
ALSO_RELOCATED = ("coal-1", "iron-1")
RETIRED = "runtime/relocate.json"   # {plan: [[x, y], ...]}: drills taken out of a plan, until scrapped
DRILL = "electric-mining-drill"

DRY_LUA = r'''
local s = game.surfaces[1]
local out, tiles = {}, {}
local mine = {%s}
for _, d in pairs(s.find_entities_filtered{area = {{%d, %d}, {%d, %d}}, name = "%s", force = "player"}) do
  local planned = mine[math.floor(d.position.x * 2 + 0.5) .. "," .. math.floor(d.position.y * 2 + 0.5)] or false
  local r = 2.49
  local ok, v = pcall(function() return d.prototype.get_mining_drill_radius() end)
  if ok and v then r = v end
  local p = d.position
  local sum, ore = 0, nil
  for _, t in pairs(s.find_entities_filtered{area = {{p.x - r, p.y - r}, {p.x + r, p.y + r}}, type = "resource"}) do
    if t.name ~= "crude-oil" then
      sum = sum + t.amount
      ore = ore or t.name
      if planned then tiles[math.floor(t.position.x) .. "," .. math.floor(t.position.y)] = t.amount end
    end
  end
  out[#out + 1] = {x = p.x, y = p.y, ore = ore, left = sum, planned = planned,
                   empty = d.status == defines.entity_status.no_minable_resources}
end
local total = 0
for _, a in pairs(tiles) do total = total + a end
rcon.print(helpers.table_to_json({drills = out, total = total}))
'''


def plan_drills(names=None):
    """{plan: [(x, y), ...]} of every plan with electric mining drills (or only `names`)."""
    import json
    from .layout import PLANS
    out = {}
    for path in sorted(PLANS.glob("*.json")):
        if names is not None and path.stem not in names:
            continue
        try:
            ents = json.loads(path.read_text(encoding="utf-8"))["entities"]
        except (OSError, ValueError, KeyError):
            continue
        spots = [(e["x"], e["y"]) for e in ents if e["item"] == DRILL]
        if spots:
            out[path.stem] = spots
    return out


def clusters(spots, size=CLUSTER):
    """The drills split into boxes (x1, y1, x2, y2) no larger than `size` a side, each holding
    its drills' mining areas."""
    cells = {}
    for x, y in spots:
        cells.setdefault((int(x // size), int(y // size)), []).append((x, y))
    out = []
    for group in cells.values():
        xs, ys = [p[0] for p in group], [p[1] for p in group]
        out.append((math.floor(min(xs)) - 1, math.floor(min(ys)) - 1, math.ceil(max(xs)) + 1, math.ceil(max(ys)) + 1))
    return out


def retired():
    import json
    from .paths import ROOT
    try:
        return json.loads((ROOT / RETIRED).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def read_drills(spots, extra=()):
    """The drills that stand in the boxes of the plan's drills: [{x, y, ore, left, empty,
    planned}] (planned: on one of `spots`) and the ore under the planned ones (each tile once).
    One bounded call per cluster."""
    import json
    from . import rcon
    drills, total = [], 0
    mine = ", ".join(f'["{round(x * 2)},{round(y * 2)}"] = true' for x, y in spots)
    for x1, y1, x2, y2 in clusters(list(spots) + [tuple(t) for t in extra]):
        reply = json.loads(rcon.lua(DRY_LUA % (mine, x1, y1, x2, y2, DRILL)).strip() or "{}")
        drills += reply.get("drills") or []
        total += reply.get("total") or 0
    seen, out = set(), []
    for d in drills:   # clusters do not overlap, but a drill on a box edge must count once
        key = (round(d["x"] * 2), round(d["y"] * 2))
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out, total


def dry(drills, total, share=DRY_SHARE, spots=()):
    """The drills that are empty, or whose ore is below `share` of their fair share of `total`
    (the plan's ore divided by the plan's standing drills). Among the drills in the box that are
    on no plan's drill spot (`spots`: every plan's, as (2x, 2y)) only the empty or nearly empty ones
    count: drills a relocation took out of the plan earlier and that still stand."""
    mine = [d for d in drills if d.get("planned")]
    if not mine:
        return []
    fair = total / len(mine)
    stray = [d for d in drills if not d.get("planned") and (round(d["x"] * 2), round(d["y"] * 2)) not in spots]
    return [d for d in mine + stray if d.get("empty") or d["left"] < share * fair]


def drop_from_plan(text, spots):
    """The plan file's text without the electric mining drills at `spots` [(x, y)], in the
    layout Plan.save writes (one entity a line). Returns (text, number dropped)."""
    import json
    data = json.loads(text)
    gone = {(round(x * 2), round(y * 2)) for x, y in spots}
    keep = [e for e in data["entities"]
            if not (e["item"] == DRILL and (round(e["x"] * 2), round(e["y"] * 2)) in gone)]
    dropped = len(data["entities"]) - len(keep)
    head = "".join(" %s: %s,\n" % (json.dumps(k), json.dumps(v, ensure_ascii=False))
                   for k, v in data.items() if k != "entities")
    lines = ",\n".join("  " + json.dumps(e, ensure_ascii=False) for e in keep)
    return "{\n%s \"entities\": [\n%s\n ]\n}\n" % (head, lines), dropped


def relocate(save=False, plans=None, quiet=False, dry_scrap=False):
    """Find the dry drills of the mining plans (`plans`: names, default the mine-* stages; "all"
    for every plan with drills). With `save`, take them out of their plan files and scrap them
    (bin/build scrap with only those drills; `dry_scrap` lists what the scrap would take and
    leaves the drills standing). Returns {plan: [drill, ...]}."""
    from .layout import PLANS
    from .paths import write_atomic
    if plans is None:
        names = set(STAGES) | set(ALSO_RELOCATED)
    elif plans == "all":
        names = None
    else:
        names = set(plans)
    found = {}
    every = {(round(x * 2), round(y * 2)) for spots in plan_drills().values() for x, y in spots}
    old = retired()
    still = {}
    for name, spots in plan_drills(names).items():
        drills, total = read_drills(spots, old.get(name, ()))
        standing = {(round(d["x"] * 2), round(d["y"] * 2)) for d in drills}
        still[name] = [t for t in old.get(name, []) if (round(t[0] * 2), round(t[1] * 2)) in standing]
        gone = dry(drills, total, spots=every)
        drills = [d for d in drills if d.get("planned")]
        fair = total / len(drills) if drills else 0
        if not quiet:
            print(f"{name:24} {len(drills):3} drills stand, ore under them {total:9,} "
                  f"(fair share {fair:8,.0f}), dry {len(gone)}")
            for d in sorted(gone, key=lambda d: (d["y"], d["x"])):
                print(f"    {d['x']:7} {d['y']:7}  {'empty' if d.get('empty') else (d.get('ore') or '-'):10} {d['left']:7,} left"
                      + ("" if d.get("planned") else "  (off the plan, still standing)"))
        if gone:
            found[name] = gone
        if drills and all(any(g["x"] == d["x"] and g["y"] == d["y"] for g in gone) for d in drills) and not quiet:
            print(f"    every drill of {name} is dry: its belts and poles can go too (bin/build scrap of its box"
                  f" after the plan leaves the queue)")
    if not save:
        return found
    import json
    from . import build
    from .paths import ROOT
    for name, gone in found.items():
        still[name] = sorted({tuple(t) for t in still.get(name, [])} | {(d["x"], d["y"]) for d in gone})
    write_atomic(ROOT / RETIRED, json.dumps({**{k: v for k, v in old.items() if k not in still},
                                             **{k: v for k, v in still.items() if v}}, indent=1) + "\n")
    for name, gone in found.items():
        path = PLANS / f"{name}.json"
        text, n = drop_from_plan(path.read_text(encoding="utf-8"), [(d["x"], d["y"]) for d in gone])
        write_atomic(path, text)
        if not quiet:
            print(f"{path.name}: {n} dry drills taken out of the plan")
        if dry_scrap:
            for x1, y1, x2, y2 in clusters([(d["x"], d["y"]) for d in gone]):
                build.scrap(x1, y1, x2, y2, dry=True, only=[(DRILL, d["x"], d["y"]) for d in gone])
    if found and not dry_scrap:
        names = walk_scrap([d for gone in found.values() for d in gone])
        if not quiet:
            print("scrapping with " + (", ".join(names) if names else "nobody: every helper is out, next pass"))
    return found


def walk_scrap(drills, workers=2):
    """Helpers walk to the drills (off every plan now) and mine them, handing in as bin/build
    scrap does. Not through robots.deconstruct: it orders deconstruction wherever a roboport is
    planned, and where none stands yet nobody ever takes the drill down."""
    from . import build, handin
    doomed = [{"name": DRILL, "x": d["x"], "y": d["y"]} for d in drills]
    free = build.helpers_free()
    if free <= 0 or not doomed:
        return []
    depots = handin.load()
    room = handin.room(depots)
    ovens = handin.ovens()
    return build.start(build.scrap_jobs(doomed, min(workers, free),
                                        lambda pos, items: handin.route(pos, items, depots, room, (), ovens)[0]),
                       build.HELPERS)


def tick(state, log=print):
    """The director's rule: after each census (runtime/census.json, every agent.census.EVERY s)
    that counts a drill on an empty tile, and anyway once in RELOCATE_EVERY censuses, take the
    dry drills of the mining plans out and scrap them. Returns the number of drills found."""
    import json
    import time
    from . import census
    try:
        c = json.loads(census.OUT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    seen = c.get("time", 0)
    if seen <= state.get("relocate_census", 0):
        return 0
    empty = sum(d.get("no_minable_resources", 0) for d in c.get("drills", []))
    if not empty and time.time() < state.get("relocate_last", 0) + RELOCATE_EVERY * census.EVERY:
        return 0
    state["relocate_census"], state["relocate_last"] = seen, time.time()
    found = relocate(save=True, quiet=True)
    n = sum(len(v) for v in found.values())
    if n:
        log(f"mining: {n} dry drills out of " + ", ".join(f"{k} ({len(v)})" for k, v in found.items())
            + " and scrapped (bin/mining relocate)")
    return n


RELOCATE_EVERY = 5    # censuses between two passes when no drill stands on an empty tile


def main():
    args = sys.argv[1:]
    if not args:
        for name, fn in STAGES.items():
            print(f"{name:14} {fn.__doc__.splitlines()[0]}")
        print("relocate       [--save [--dry]] [--all | PLAN...]  dry drills: list, or take them out of their")
        print("               plans and scrap them (--dry: the plan files change, the scrap only lists)")
        return
    if args[0] == "ore":
        return ore_report()
    if args[0] == "relocate":
        rest = [a for a in args[1:] if not a.startswith("--")]
        plans = "all" if "--all" in args else (rest or None)
        found = relocate(save="--save" in args, plans=plans, dry_scrap="--dry" in args)
        print(sum(len(v) for v in found.values()), "dry drills" + ("" if "--save" in args else " (--save takes them out and scraps them)"))
        return
    for name in (list(STAGES) if args[0] == "all" else [args[0]]):
        plan = STAGES[name]()
        if plan.problems or ("-q" not in args and args[0] != "all"):
            print(plan.draw())
        path = plan.save()
        print(path, len(plan.entities), "entities, drills:", getattr(plan, "drills", 0), plan.bill())
