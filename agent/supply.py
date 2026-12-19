"""Builder supply: the intake that moves plates from the bus lanes into the builders' depots.

Builders pay for everything from depot chests (config/depots.json). Three plain inserters
(plans/iron-first.json, about 150 plates a minute) were the whole iron intake, so every
builder waited for iron while half the iron furnaces stood blocked. This generator lays
fast inserters with a chest each on free ground west of the iron lane (x = 8.5) and writes
their chests into config/depots.json. More rows: add to ROWS and run `bin/supply`.

  bin/supply            write plans/builder-iron.json and the depot entries
  bin/supply --dry      print only
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LANE_X = 8.5                                   # the iron lane (docs/base.md)
ROWS = []   # none: any intake ahead of the science rows starves them (twice on 2026-12-19); builders are
            # supplied by the depot chests of the outposts (bin/expand units, east-iron). Add rows only
            # behind a priority splitter that gives the bus first call.
# Poles of the bus stand at (7.5,-54.5) and (7.5,-48.5): the inserters are in their supply area.


def plan():
    entities = []
    for y in ROWS:
        entities.append({"item": "iron-chest", "x": LANE_X - 2, "y": y})
        entities.append({"item": "fast-inserter", "x": LANE_X - 1, "y": y, "drop": "west"})
    return {"name": "builder-iron",
            "description": "Builder supply: fast inserters from the iron lane into depot chests (agent/supply.py).",
            "entities": entities}


def depots():
    return [{"item": "iron-plate", "chest": [LANE_X - 2, y], "stand": [LANE_X - 3, y]} for y in ROWS]


def main(argv):
    p = plan()
    if "--dry" in argv:
        print(json.dumps(p, indent=1))
        return
    (ROOT / "plans" / "builder-iron.json").write_text(json.dumps(p, indent=1) + "\n", encoding="utf-8")
    path = ROOT / "config" / "depots.json"
    have = json.loads(path.read_text(encoding="utf-8"))
    seen = {tuple(d["chest"]) for d in have}
    new = [d for d in depots() if tuple(d["chest"]) not in seen]
    if new:
        path.write_text(json.dumps(have + new, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"builder-iron: {len(p['entities'])} entities, {len(new)} new depot entries")


if __name__ == "__main__":
    main(sys.argv[1:])
