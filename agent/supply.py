"""Builder supply: splitter taps that send a share of each bus lane to the builders' depots.

Builders pay for everything from depot chests (config/depots.json). Inserters placed on a
lane ahead of the science rows took first call on the plates and starved the rows twice
(2026-12-19); after they were withdrawn the builders lived on a thin tap and waited for
iron. A splitter shares instead of taking first: it sends `share` of what the lane carries
into a branch belt that ends in a block of depot chests. When those chests are full the
branch backs up and the splitter passes everything on to the rows: the depots fill only
while they are below what the builders need, then science gets the whole lane again.

The user's order (2026-12-19 23:00): growing the factory comes before research; share 1/2.
The user's order (2026-12-20 00:40): science gets its iron first. The bus iron lane is the
science lane: lane 8 is all the rows have (home ore runs out), and a half splitter upstream of
every row plus steel-1's half left the rows a quarter (5 packs/min, 1 of 42 labs). A walking
builder cannot set a splitter's output priority, so the iron tap is CLOSED by default
(share 0): its branch belt is turned to face the lane and side-loads the split half straight
back onto it. The builders' iron comes from the outposts' depots and the rows' tail chests
(depot="tail" in agent/base.py), which get only what every row leaves: self-limiting. Once the
builder sets `priority` on splitters (patch in the 2026-12-20 report), `--share 1/2` with
priority to the lane gives the same order with the chests as overflow. Sizes follow the factory, never fixed counts: the chests hold the hour's need of
the plans the builders work on next (agent/schedule.py, the same need `bin/schedule`
reports), the inserters take the most the branch can carry (share x belt rate), and the
plan never shrinks below what already stands.

  bin/supply                 write plans/builder-iron.json (closed) and plans/builder-copper.json
  bin/supply --share 1/2     open the iron tap again (half the science lane to the depots)
  bin/supply --dry           print the layout and the numbers only
  bin/supply --share 3/4     a second lane splitter upstream (1/2 + 1/4 of the lane)
  bin/supply depots          the config/depots.json lines of the taps (to add by hand)
  bin/supply status          depot stock, inflow a minute, lane load at the split, science
  bin/supply status --watch 60   measure the inflow over 60 s (two bounded reads)

Layout (docs/supply.md): each tap is a splitter on the lane (top-left tile `split`), its
right output turns east, dives under the next lanes and comes up at `exit`; the branch belt
then runs along `row` with fast inserters and iron chests beside it (`sides`). Builders
stand on the free row between the two blocks (`stand`).
"""
import json
import math
import sys
import time
from fractions import Fraction
from pathlib import Path

from .paths import ROOT

PLANS = ROOT / "plans"
STATE = ROOT / "runtime" / "supply.json"

CHEST_SLOTS = 32          # game: iron-chest inventory size
PLATE_STACK = 100         # game: stack size of iron, copper and steel plates
BELT_PER_MIN = 900        # game: transport-belt 15 items/s (both sides)
FAST_SWINGS = 144         # game: fast-inserter rotation 0.04 a tick -> 144 swings a minute, hand 1 (no stack bonus)
SHARES = ("0", "1/2", "3/4")   # 0: closed; the rest is what the ground at the bus head can lay (docs/supply.md: why 1/4 cannot)
IRON_SHARE = "0"          # science first (2026-12-20): the iron tap is closed unless asked for

# The taps. Tiles are top-left (Plan.add); the bus lanes are x = 8 iron, 11 copper, 14 the
# last lane of the group; rows of the factory branch off from y = -39 (iron) / -51 (copper),
# so a split at y = -37 / -39 is upstream of every row. Chosen from the live map
# (bin/world map 0 -45 30 -28, runtime/world.db): the tiles east of the splitters at x = 9 and
# 12 are free, x 15..31 / y -42..-31 is free ground between the bus and the coal field.
TAPS = {
    "iron-plate": {
        "plan": "builder-iron", "lane": 8, "split": -37, "exit": 15,
        "sources": ["iron-1", "mine-iron-3", "mine-iron-4"],   # plans whose plates run on this lane
        # the second splitter for 3/4 (upstream); its right output is the old depot chest
        # (9.5,-35.5), which has to be scrapped first
        "split2": -35,
        "path": [(16, -38, "south"), (16, -37, "south"), (16, -36, "south"), (16, -35, "south"), (16, -34, "east")],
        "row": -34, "x": (17, 30), "sides": ("north", "south"),
    },
    "copper-plate": {
        "plan": "builder-copper", "lane": 11, "split": -39, "exit": 15,
        "sources": ["copper-1", "mine-copper-2"],
        "path": [(16, -40, "east")],
        # x 28 is left free: a belt facing (29,-40) would side-load onto power-4's coal belt
        "row": -40, "x": (17, 27), "sides": ("south",),
    },
}
STAND_ROW = -37           # layout: the walkway row between the copper and the iron chests
STEP = {"north": (0, -1), "south": (0, 1), "east": (1, 0), "west": (-1, 0)}


# --- sizes ------------------------------------------------------------------------------------

def chest_holds():
    return CHEST_SLOTS * PLATE_STACK


def hour_need(world=None, graph=None, plans=None):
    """{plate: n} the wanted plans take in the scheduler's hour (agent/schedule.py builder_supply:
    the queue top down, plans with research done, up to an hour of the builders' entities)."""
    from . import schedule
    if plans is None:
        world, graph, plans = schedule.load(world)
    try:
        queue = json.loads((ROOT / "config" / "build-queue.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        queue = []
    need = {"iron-plate": 0.0, "copper-plate": 0.0, "steel-plate": 0.0}
    ents = 0
    for n in [q for q in queue if q in plans]:
        p = plans[n]
        if not p.missing or p.locked or p.unmade:
            continue
        if ents > schedule.HOUR * schedule.ROUND * schedule.TEAMS:
            break
        ents += len(p.missing)
        need["iron-plate"] += p.iron
        need["copper-plate"] += p.copper
        need["steel-plate"] += p.raw.get("steel-plate", 0)
    return {k: round(v) for k, v in need.items()}, world


def sizes(item, need, share, standing=0):
    """Chests and inserters a tap wants: the chests hold the hour's need (never fewer than
    stand already), at least as many inserters as the branch needs to take all it carries."""
    branch = float(Fraction(share)) * BELT_PER_MIN
    take = math.ceil(branch / FAST_SWINGS)
    hold = math.ceil(need / chest_holds()) if need else 0
    if branch == 0:   # closed: keep what stands, add nothing
        return {"branch_per_min": 0, "chests": standing, "for_intake": 0, "for_need": hold}
    return {"branch_per_min": round(branch), "chests": max(take, hold, standing), "for_intake": take, "for_need": hold}


# --- layout -----------------------------------------------------------------------------------

def stand_for(p, cx, cy, side, taken):
    """A free tile a builder stands on to empty the chest at tile (cx, cy): the walkway row
    first, then the tiles beyond the chest."""
    ox, oy = STEP[side]
    tries = [(cx, STAND_ROW)] + [(cx + dx, cy + k * oy) for k in (1, 2) for dx in (0, -1, 1)]
    for t in tries:
        if t not in taken and p._can(*t) and abs(t[1] - cy) <= 5:
            return t
    return None


def layout(item, want, share="1/2", world=None):
    """One tap as a layout.Plan: splitter(s), branch, chests. `want`: chests to place."""
    from .layout import Plan
    t = TAPS[item]
    p = Plan(t["plan"], "", world=world)
    lx, sy, ex = t["lane"], t["split"], t["exit"]
    # the splitter stands over the lane belt (the build swaps the belt piece for it)
    p.add("splitter", lx, sy, dir="north", replace=True)
    # closed: the branch's first piece faces the lane, so the split half side-loads back onto it
    p.add("transport-belt", lx + 1, sy - 1, dir="west" if share == "0" else "east")
    p.add("underground-belt", lx + 2, sy - 1, dir="east", ug="input")
    p.add("underground-belt", ex, sy - 1, dir="east", ug="output")
    if share == "3/4":
        if "split2" not in t:
            p.problems.append(f"{item}: no ground for a second splitter")
        else:
            s2 = t["split2"]
            p.add("splitter", lx, s2, dir="north", replace=True)
            p.add("transport-belt", lx + 1, s2 - 1, dir="east")
            p.add("underground-belt", lx + 2, s2 - 1, dir="east", ug="input")
            # comes up beside the branch's way down and side-loads onto it
            p.add("underground-belt", ex, s2 - 1, dir="east", ug="output")
    elif share not in ("0", "1/2"):
        p.problems.append(f"share {share}: only {', '.join(SHARES)} fit the bus head")
    for x, y, d in t["path"]:
        p.add("transport-belt", x, y, dir=d)
    row, (x0, x1) = t["row"], t["x"]
    taken = set()
    depots, ins, j = [], 0, 0
    for x in range(x0, x1 + 1):
        p.add("transport-belt", x, row, dir="east")
        for side in t["sides"]:
            ox, oy = STEP[side]
            if j % 3 == 2:   # a small pole on every third tile powers the inserters on both sides of it
                p.add("small-electric-pole", x + ox, row + oy, optional=True)
                continue
            if len(depots) >= want:
                continue
            chest = (x + 2 * ox, row + 2 * oy)
            if not (p._can(x + ox, row + oy) and p._can(*chest)):
                continue
            stand = stand_for(p, *chest, side, taken | {chest})
            if not stand:
                continue
            p.add("fast-inserter", x + ox, row + oy, drop=side)
            p.add("iron-chest", *chest)
            taken.add(stand)
            ins += 1
            depots.append({"item": item, "chest": [chest[0] + 0.5, chest[1] + 0.5], "stand": [stand[0] + 0.5, stand[1] + 0.5]})
        j += 1
        if len(depots) >= want and j % 3 == 0:
            break
    # the belt must not end facing another belt (it would side-load onto it)
    end = (x + 1, row)
    if p.world.solid.get(end) in ("transport-belt", "underground-belt", "splitter"):
        p.problems.append(f"{item}: the branch at {x},{row} would side-load onto the {p.world.solid[end]} at {end}")
    p.depots = depots
    return p


def describe(item, p, sz, share, need):
    t = TAPS[item]
    got = len(p.depots)
    lane = {"iron-plate": "iron", "copper-plate": "copper"}[item]
    if share == "0":
        return (f"Builders' {lane} tap, CLOSED (science first, 2026-12-20): the splitter on the bus {lane} lane x={t['lane']} "
                f"at y={t['split'] + 0.5} stays, but the branch's first belt faces the lane and side-loads the split half back "
                f"onto it, so the whole lane runs on to the rows. The {got} chests at x {t['x'][0]}..{t['x'][1]}, y {t['row'] + 0.5} "
                f"keep what they hold for the builders. Builders' iron: outpost depots and the rows' tail chests. "
                f"`bin/supply --share 1/2` opens it. agent/supply.py")
    return (f"Builders' {lane} tap: a splitter on the bus {lane} lane x={t['lane']} at y={t['split'] + 0.5} (upstream of every row) "
            f"sends {share} of the lane (at most {sz['branch_per_min']}/min) under the bus to {got} iron chests at "
            f"x {t['x'][0]}..{t['x'][1]}, y {t['row'] + 0.5} filled by fast inserters ({got * FAST_SWINGS}/min). "
            f"The chests hold {got * chest_holds()} for the {need} the next hour of building takes; when they are full "
            f"the branch backs up and the whole lane runs on to the rows. agent/supply.py")


def build(share=IRON_SHARE, dry=False, out=print):
    from .world import World
    need, _ = hour_need()
    world = World()
    report = {}
    for item, t in TAPS.items():
        old = PLANS / f"{t['plan']}.json"
        standing = 0
        if old.exists():
            standing = sum(1 for d in json.loads(old.read_text(encoding="utf-8")).get("depots") or [])
        sz = sizes(item, need.get(item, 0), share if item == "iron-plate" else "1/2", standing)
        tap_share = share if item == "iron-plate" else "1/2"
        p = layout(item, sz["chests"], tap_share, world)
        p.description = describe(item, p, sz, tap_share, need.get(item, 0))
        info = {"kind": "tap" if tap_share != "0" else "tap-closed", "item": item, "share": tap_share, "at": [t["lane"] + 1, t["split"] + 0.5],
                "depot_intake": 0 if tap_share == "0" else min(sz["branch_per_min"], len(p.depots) * FAST_SWINGS),
                "chests": len(p.depots), "holds": len(p.depots) * chest_holds(), "need_hour": need.get(item, 0),
                "chests_for_need": sz["for_need"], "chests_for_intake": sz["for_intake"],
                # the scheduler credits the tap with min(intake, what these plans make) (schedule.builder_supply)
                "needs": t["sources"], "gives": {}}
        report[item] = {"plan": t["plan"], **info, "problems": p.problems}
        out(f"{t['plan']}: {item} share {tap_share}: branch {sz['branch_per_min']}/min, {len(p.depots)} chests "
            f"(need {sz['for_need']} for {need.get(item, 0)} an hour, {sz['for_intake']} for the intake), "
            f"{len(p.entities)} entities" + (f"; PROBLEMS: {p.problems}" if p.problems else ""))
        if dry or p.problems:
            continue
        p.save(x=info, depots=p.depots)
    return report


def depot_lines():
    lines = []
    for t in TAPS.values():
        path = PLANS / f"{t['plan']}.json"
        if path.exists():
            lines += json.loads(path.read_text(encoding="utf-8")).get("depots") or []
    return lines


# --- status -----------------------------------------------------------------------------------

READ = r'''
local p = helpers.json_to_table([==[%s]==])
local s = game.surfaces[1]
local out = {chests = {}, belts = {}}
for _, c in ipairs(p.chests) do
  local e = s.find_entity("iron-chest", {c[1], c[2]})
  if e then out.chests[#out.chests + 1] = {c[1], c[2], e.get_inventory(defines.inventory.chest).get_item_count()} end
end
for _, b in ipairs(p.belts) do
  local e = s.find_entities_filtered{position = {b[1], b[2]}, type = {"transport-belt", "splitter", "underground-belt"}}[1]
  if e then
    local n = 0
    for i = 1, e.get_max_transport_line_index() do n = n + #e.get_transport_line(i) end
    out.belts[#out.belts + 1] = {b[1], b[2], e.name, n}
  end
end
rcon.print(helpers.table_to_json(out))
'''


def read_live():
    """One bounded call: the tap chests (by position) and a few lane and branch belt tiles."""
    from . import rcon
    chests, belts = [], []
    for t in TAPS.values():
        path = PLANS / f"{t['plan']}.json"
        if path.exists():
            chests += [d["chest"] for d in json.loads(path.read_text(encoding="utf-8")).get("depots") or []]
        lx, sy = t["lane"], t["split"]
        belts += [[lx + 0.5, sy + 1.5], [lx + 0.5, sy - 0.5], [t["x"][0] + 0.5, t["row"] + 0.5]]
    out = rcon.lua(READ % json.dumps({"chests": chests, "belts": belts}))
    return json.loads(out)


def science_rate():
    """Packs made a minute over the last 5 minutes (runtime/world.db samples)."""
    import sqlite3
    db = sqlite3.connect(f"file:{ROOT / 'runtime' / 'world.db'}?mode=ro", uri=True, timeout=10)
    latest = db.execute("select max(time) from sample").fetchone()[0] or 0
    out = {}
    for pack in ("automation-science-pack", "logistic-science-pack", "chemical-science-pack"):
        row = db.execute("select avg(value) from sample where key = ? and time > ?", (f"made:{pack}", latest - 300)).fetchone()
        out[pack] = round(row[0] or 0, 1)
    return out


def status(watch=0, out=print):
    live = read_live()
    now = time.time()
    if watch:
        time.sleep(watch)
        later = read_live()
        dt = max(1.0, time.time() - now)
    held = sum(c[2] for c in live["chests"])
    state = {}
    try:
        state = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    if watch:
        inflow = (sum(c[2] for c in later["chests"]) - held) * 60 / dt
        how = f"over {dt:.0f} s"
        held, now = sum(c[2] for c in later["chests"]), time.time()
        live = later
    elif state.get("time"):
        inflow = (held - state["held"]) * 60 / max(1.0, now - state["time"])
        how = f"since the last status {now - state['time']:.0f} s ago (less what builders took)"
    else:
        inflow, how = None, "no earlier reading"
    need, _ = hour_need()
    for item, t in TAPS.items():
        path = PLANS / f"{t['plan']}.json"
        plan = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        x = plan.get("x") or {}
        mine = {tuple(d["chest"]) for d in plan.get("depots") or []}
        have = [c for c in live["chests"] if (c[0], c[1]) in mine]
        stock = sum(c[2] for c in have)
        hold = len(mine) * chest_holds()
        mode = ("not built" if not have else
                f"filling ({x.get('share', '1/2')} of the lane)" if stock < min(hold, need.get(item, 0)) else
                "full: the whole lane runs on to the rows")
        out(f"{t['plan']:15} {item}: {len(have)}/{len(mine)} chests stand, hold {stock} of {hold}; "
            f"the next hour of building takes {need.get(item, 0)} -> {mode}")
    for b in live["belts"]:
        out(f"  belt ({b[0]},{b[1]}) {b[2]}: {b[3]} items on the tile (8 = full)")
    out(f"depot inflow: " + (f"{inflow:+.0f}/min {how}" if inflow is not None else how))
    out("science made/min (5 min): " + ", ".join(f"{k.split('-')[0]} {v}" for k, v in science_rate().items()))
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps({"time": now, "held": held}) + "\n", encoding="utf-8")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    words = [a for a in argv if not a.startswith("--")]
    share = IRON_SHARE
    if "--share" in argv:
        share = argv[argv.index("--share") + 1]
        words = [w for w in words if w != share]
    if words[:1] == ["status"]:
        watch = int(argv[argv.index("--watch") + 1]) if "--watch" in argv else 0
        return status(watch)
    if words[:1] == ["depots"]:
        for d in depot_lines():
            print(json.dumps(d))
        return
    if words:
        sys.exit(__doc__)
    report = build(share, dry="--dry" in argv)
    if "--dry" in argv:
        print(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
