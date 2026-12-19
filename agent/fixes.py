"""Small generated repairs between the plans of other generators (docs/fixes.md).

  bin/fixes                  list the fixes
  bin/fixes NAME [-q]        generate plans/fix-NAME.json (picture unless -q)
  bin/fixes all [-q]         every fix
  bin/fixes depots           the config/depots.json lines the fixes' chests need (printed, not written)

A fix is a plan like any other: it keeps off every other plan's ground, is checked with
`bin/build check plans/fix-X.json --partial`, `bin/oil check fix-X` and `bin/lint fix-X`, and is
queued through config/plan-graph.json. Nothing here is placed by hand.

  fix-engine-depot   a chest of engine units beside the engine lane: builders cannot hand-craft
                     engine units (advanced crafting), so every plan with a pump or a car part
                     in it (oil-west: 1 pump) waited for a depot nobody filled.
"""
import json
import sys

from .layout import Plan

ENGINE = "engine-unit"
# The engine row's product belt (plans/blue-engine.json) runs east along y = -166 and turns
# north at x = 53; that corner tile is the one piece of the engine lane that stands before
# blue-pack is built. The inserter stands east of it and drops east into the chest.
ENGINE_CORNER = (53, -166)
ENGINE_STACKS = 1          # the chest's bar: 50 engine units, then the lane has all of them again


def engine_depot():
    """A chest of engine units for the builders, filled from the corner of the engine lane."""
    p = Plan("fix-engine-depot", engine_depot.__doc__)
    x, y = ENGINE_CORNER
    lane = p.reserved.get((x, y))
    if not lane or lane[1] != "transport-belt":
        p.problems.append(f"no plan lays the engine lane at {x},{y}: regenerate after bin/blue all")
        return p
    p.add("inserter", x + 1, y, drop="east")
    p.add("iron-chest", x + 2, y, bar=ENGINE_STACKS)
    p.add("small-electric-pole", x + 1, y - 1)    # 3 tiles from the row's pole at (52, -169)
    return p


def engine_depot_entries():
    x, y = ENGINE_CORNER
    return [{"item": ENGINE, "chest": [x + 2.5, y + 0.5], "stand": [x + 2.5, y + 1.5]}]


FIXES = {"fix-engine-depot": (engine_depot, engine_depot_entries)}


def depots():
    """Depot entries of all fixes whose plan file exists."""
    from .layout import PLANS
    return [d for name, (_, entries) in FIXES.items() if (PLANS / f"{name}.json").exists() for d in entries()]


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if not args:
        for name, (fn, _) in FIXES.items():
            print(f"{name:18} {fn.__doc__}")
        return
    if args[0] == "depots":
        for d in depots():
            print(" " + json.dumps(d, ensure_ascii=False) + ",")
        return
    want = list(FIXES) if args[0] == "all" else [args[0]]
    for name in want:
        if name not in FIXES:
            sys.exit(f"unknown fix {name}; one of: {', '.join(FIXES)}")
        p = FIXES[name][0]()
        if p.problems:
            raise SystemExit(f"{name}: cannot lay this out:\n  " + "\n  ".join(p.problems))
        if "-q" not in args:
            print(p.draw())
        print(p.save(), len(p.entities), "entities:", p.bill())
