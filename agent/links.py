"""The belts between stages that no stage generator owned (docs/roadmap.md, config/interfaces.json).

  bin/links                 the plans
  bin/links all [-q]        generate them in order and check each (bin/oil check)
  bin/links NAME [-q]       one of them

  stone-link    stone from mine-stone-1's belt to the brick furnaces of brick-1 at (-70,-42),
                and coal from the iron furnace line to the coal belt of mine-stone-1's own
                brick furnaces (the chest that was refilled by hand)
  stone-north   the other half of that stone north along the west edge and east above the blue
                bands to (62,-210): the stone lane of the purple pack's rails (late.py)
  rocket-feed   iron ore from the east iron patch (bands C and D) along the east trunk to the
                rocket block's inlet (108,-16), and coal from the trunk's coal belt to (110,47)
  rocket-stock  the one-off ingredients of the rocket silo (rocket-kit's chests) taken from the
                rocket block's own belts instead of carried in by hand

Every plan here only adds to what stands: where it needs a splitter in a belt of a built plan,
the built plan's file carries the same splitter (see `PATCHES`), so `bin/build repair` of the
old plan does not turn it back into a belt.
"""
import json
import sys

from . import layout, oil
from .layout import Plan
from .paths import ROOT, write_atomic

PLANS = ROOT / "plans"

STONE_TAP = (-78, 15)        # splitter (facing east, tiles (-78,15) and (-78,16)) in mine-stone-1's belt
BRICK_IN = (-70, -42)        # first belt of brick-1, heading east
STONE_LANE = (62, -210)      # late.py: the stone lane starts here, heading north
COAL_TAKE = (-58, -25)       # mine-iron-3's coal column (x = -58, flowing south)
STONE_COAL = (-70, 18)       # joins the head of mine-stone-1's coal belt (-70,17) from the south

# Entities swapped in the files of plans that stand: (plan, old entity, new entity).
PATCHES = [
    ("mine-stone-1", {"item": "transport-belt", "x": -77.5, "y": 16.5, "dir": "east"},
     {"item": "splitter", "x": -77.5, "y": 16.0, "dir": "east"}),
]


def patch_built():
    """Bring the files of standing plans in line with the splitters the links put into them."""
    for name, old, new in PATCHES:
        path = PLANS / f"{name}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        ents = data["entities"]
        same = lambda e, o: all(e.get(k) == v for k, v in o.items())
        if any(same(e, new) for e in ents):
            continue
        hits = [i for i, e in enumerate(ents) if same(e, old)]
        if len(hits) != 1:
            raise SystemExit(f"{name}: expected one {old}, found {len(hits)}")
        ents[hits[0]] = {**{k: v for k, v in ents[hits[0]].items() if k not in old}, **new}
        text = path.read_text(encoding="utf-8")
        line = json.dumps(old)
        if line in text:   # keep the file's one-entity-a-line layout
            write_atomic(path, text.replace(line, json.dumps(new), 1))
        else:
            write_atomic(path, json.dumps(data, indent=1) + "\n")
        print(f"patched {path.name}: {old['item']} at ({old['x']}, {old['y']}) -> {new['item']}")


# Plans whose pole line reaches the standing network only over poles that another unbuilt plan
# lays: (plan, the other plan). The poles on the way are written into the plan's own file too
# (the same pole in two plans is one pole), so either can be built first. A regeneration of the
# plan does the same by itself (layout.Plan.wire); this is for plans that are slow to regenerate.
SHARED_POLES = [("coal-nw-1", "oil-west")]


def share_poles():
    import math
    import sqlite3
    db = sqlite3.connect(ROOT / "runtime" / "world.db")
    live = [(x, y) for x, y in db.execute("select x, y from entity where type = 'electric-pole'")]
    reach = 7.5

    def poles(data):
        return [(e["x"], e["y"]) for e in data["entities"] if e["item"] == "small-electric-pole"]

    for name, other in SHARED_POLES:
        path = PLANS / f"{name}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        mine = set(poles(data))
        theirs = [t for t in poles(json.loads((PLANS / f"{other}.json").read_text(encoding="utf-8")))
                  if t not in mine]

        def stands(t):
            return any(abs(t[0] - c[0]) <= reach and math.dist(t, c) <= reach for c in live)

        # From the poles of this plan that already reach a standing one, outwards.
        lit = {t for t in mine if stands(t)}
        todo = list(lit)
        while todo:
            a = todo.pop()
            for b in mine - lit:
                if math.dist(a, b) <= reach:
                    lit.add(b)
                    todo.append(b)
        dark = mine - lit
        if not dark:
            print(f"{name}: its poles reach the network by themselves")
            continue
        # Breadth first from the dark poles over the other plan's, to a lit or standing pole.
        prev, todo, goal = {t: None for t in dark}, list(dark), None
        while todo and goal is None:
            step = []
            for a in todo:
                for b in theirs:
                    if b in prev or math.dist(a, b) > reach:
                        continue
                    prev[b] = a
                    step.append(b)
                    if stands(b) or any(math.dist(b, c) <= reach for c in lit):
                        goal = b
                        break
                if goal:
                    break
            todo = step
        if goal is None:
            print(f"{name}: no way to a standing pole over the poles of {other}")
            continue
        add, at = [], goal
        while at is not None and at not in mine:
            add.append(at)
            at = prev[at]
        text = path.read_text(encoding="utf-8")
        cut = text.rindex("\n ]")
        lines = "".join(",\n  " + json.dumps({"item": "small-electric-pole", "x": x, "y": y})
                        for x, y in reversed(add))
        write_atomic(path, text[:cut] + lines + text[cut:])
        json.loads(path.read_text(encoding="utf-8"))
        print(f"{name}: {len(add)} poles of {other}'s line are now in its own file too")


def pole_for(p, x, y, near):
    """A small pole on the first free tile of `near` and a wire to the nearest pole."""
    for t in near:
        if p._can(*t):
            p.add("small-electric-pole", *t)
            return t
    p.problems.append(f"no room for a pole near {x},{y}")


def stone_link():
    """Stone from mine-stone-1's belt (splitter at (-78,15..16)) north along x = -78 to brick-1's first belt (-70,-42); coal by one inserter from mine-iron-3's coal column to the coal belt of mine-stone-1's brick furnaces."""
    # stone-north swaps one of this plan's belts for a splitter: its ground is not in the way.
    p = Plan("stone-link", stone_link.__doc__, reserve=[q.stem for q in PLANS.glob("*.json") if q.stem != "stone-north"])
    p.phase = 0
    p.add("splitter", *STONE_TAP, dir="east", replace=True)
    # North, clear of the ammo line x = -73 and the turrets on it, then east into brick-1.
    # The last three belts run east along y = -42: stone-north swaps the middle one for a splitter.
    p.route((STONE_TAP[0] + 1, STONE_TAP[1]), (BRICK_IN[0] - 3, BRICK_IN[1]), last="east",
            avoid={(STONE_TAP[0] + 1, STONE_TAP[1] + 1), (-72, -43), (-72, -42), (-71, -43), (-71, -42)})
    p.belt([(BRICK_IN[0] - 2, BRICK_IN[1]), (BRICK_IN[0] - 1, BRICK_IN[1])])
    # Coal: 4 brick furnaces burn 5.4/min; one inserter moves 50.
    p.phase = 1
    cx, cy = COAL_TAKE
    p.add("inserter", cx - 1, cy, drop="west")
    p.route((cx - 2, cy), STONE_COAL, last="north")
    return p


def stone_north():
    """Half of the stone at brick-1's door (splitter at (-72,-43..-42)) north along the west edge and east above the blue bands to (62,-210), where late.py's stone lane starts (rails for the purple pack, 97/min)."""
    p = Plan("stone-north", stone_north.__doc__)
    # The splitter takes the place of stone-link's last belt before brick-1: north half on.
    p.add("splitter", -72, -43, dir="east", replace=True)
    p.add("transport-belt", -71, -42, dir="east")
    # Keep off the bus columns where lanes still grow north (the second iron lane x = 59 starts
    # at (59,-153)): the belt dives under them.
    lanes = {(x, y) for x in range(8, 60, 3) for y in range(-340, -142)}
    p.route((-71, -43), (STONE_LANE[0], STONE_LANE[1] + 1), last="north", avoid=lanes)
    return p


ROCKET_ORE = (108, -16)      # rocket.ORE_IN: iron ore arrives here heading east
ROCKET_COAL = (110, 47)      # rocket.COAL_IN: coal arrives here heading east
ORE_Y = -22                  # the ore belt's row south of the east trunk (poles -29, coal -28, plates -27, steel -26; oil-east's poles on -25)
COAL_OFF = (101, -29)        # two inserters here take coal off the trunk's coal belt (y = -28)


def rocket_feed():
    """Iron ore for the rocket block: bands C and D of the east iron patch (15 drills, 450 ore/min; two more sites have a tree on the ore), west along y = -22 south of the east trunk and down to the inlet (108,-16). Coal for its plastic: a third inserter at coal-1's belt, two inserters off the trunk's coal belt at x = 101..102, south along x = 100 to the inlet (110,47)."""
    from . import outposts as op
    p = op.stage("rocket-feed", rocket_feed)
    # A tree that stands on ore: the builder's placement test (agent/build.py) names the ore under
    # it as the thing in the way and refuses the piece instead of cutting the tree. Until that is
    # mended nothing of this plan goes on such a tile.
    p.world.wild -= {t for t in p.world.wild if t in p.world.ore}
    p.description = rocket_feed.__doc__
    # Phase 0: coal (short, and the plastic of the block waits for nothing else).
    p.phase = 0
    tx, ty = op.COAL_TAP
    p.add("inserter", tx, ty + 2, drop="east")              # (56,-27): a third one off coal-1's column x = 55
    p.add("transport-belt", tx + 1, ty + 2, dir="north")    # into the foot of the trunk's coal belt (57,-28)
    cx, cy = COAL_OFF
    for x in (cx, cx + 1):
        p.add("inserter", x, cy, drop="north")
    p.belt([(cx + 1, cy - 1), (cx, cy - 1)])
    p.route((cx - 1, cy - 1), (ROCKET_COAL[0] - 1, ROCKET_COAL[1]), last="east")
    # Phase 1: the ore belt from the trunk's east end to the inlet (it can be laid before the drills).
    p.phase = 1
    ix = op.IRON_ROW[0]
    free = lambda x: next(y for y in (ORE_Y, ORE_Y + 1, ORE_Y - 1, ORE_Y + 2, ORE_Y + 3) if p._can(x, y))
    x = ix - 5
    start = (x, free(x))
    at = start
    while x - 60 > ROCKET_ORE[0] + 8:
        x -= 60
        to = (x, free(x))
        p.route(at, to, last="west")
        at = (x - 1, free(x - 1))
        if at[1] != to[1]:
            p.problems.append(f"ore belt: no straight step at {to}")
    p.route(at, (ROCKET_ORE[0], ROCKET_ORE[1] - 1), last="south")
    # Phase 2: band C, its ore around the furnace block to the head of that belt; band D joins it.
    p.phase = 2
    n_c, end_c = p.mine_band("iron-ore", op.BAND_Y["C"], op.PATCH[0], op.PATCH[2], flow="west")
    p.belt([(end_c[0] - 1, end_c[1]), (end_c[0] - 8, end_c[1])])
    join = (end_c[0] - 6, end_c[1])
    p.route((end_c[0] - 9, end_c[1]), (start[0] + 1, start[1]), last="west", avoid={(join[0], join[1] + 1)})
    p.wire((end_c[0] - 1, end_c[1] - 1), (op.PATCH[0] - 1, op.BAND_Y["A"] - 1))
    p.phase = 3
    n_d, end_d = p.mine_band("iron-ore", op.BAND_Y["D"], op.PATCH[0], op.PATCH[2], flow="west")
    p.route((end_d[0] - 1, end_d[1]), (join[0], join[1] + 1), last="north")
    p.wire((end_d[0] - 1, end_d[1] - 1), (op.PATCH[0] - 1, op.BAND_Y["A"] - 1))   # to band A's poles (east-iron-1), not B's
    p.drills = n_c + n_d
    p.description += f" ({n_c} + {n_d} drills when planned.)"
    return p


def tie(p, name, through, reach=7.5):
    """Wire every group of `name`'s poles that has no power by itself to the nearest pole that
    has: by itself = through the poles that stand and those of the plans in `through` and of
    p. (rocket-smelt's copper furnaces and drills reached the network only over the poles of
    rocket-rows, a plan that waits for three more technologies.) Returns the wires laid."""
    import math
    tile = lambda e: (round(e["x"] - 0.5), round(e["y"] - 0.5))
    is_pole = lambda e: e["item"] in ("small-electric-pole", "medium-electric-pole")
    load = lambda n: [tile(e) for e in json.loads((PLANS / f"{n}.json").read_text(encoding="utf-8"))["entities"] if is_pole(e)]
    mine = load(name)
    live = {t for t, item in p.world.solid.items() if item in ("small-electric-pole", "medium-electric-pole")}
    for n in through:
        live.update(load(n))
    laid = 0
    for _ in range(12):
        live.update(tile(e) for e in p.entities if is_pole(e))
        lit, todo = set(live), list(live)
        while todo:
            a = todo.pop()
            for b in mine:
                if b not in lit and math.dist(a, b) <= reach:
                    lit.add(b)
                    todo.append(b)
        dark = [t for t in mine if t not in lit]
        if not dark:
            return laid
        d, a, b = min((abs(a[0] - b[0]) + abs(a[1] - b[1]), a, b) for a in dark for b in lit)
        p.wire(b, a)
        live.add(a)
        laid += 1
    p.problems.append(f"{name}: {len(dark)} poles still without power")
    return laid


def rocket_feed_tied():
    p = rocket_feed()
    p.phase = 0
    n = tie(p, "rocket-smelt", ["oil-east", "east-iron-1"])
    p.description += f" {n} pole links so that all of rocket-smelt has power without rocket-rows."
    # East of the cut the east plant (agent/expand.py x-east-plant) owns the ground: bands C and D
    # and the ore belt there were replaced by it, so a regenerated rocket-feed stops at the cut.
    from .expand import EAST
    import math
    cut = EAST["feed_cut"]
    kept = [e for e in p.entities if math.floor(e["x"]) < cut]
    if len(kept) < len(p.entities):
        p.entities = kept
        p.description += (f" East of x = {cut} it was replaced by the east plant (agent/expand.py east_feed: its drills and "
                          f"its ore belt there); the ore belt west of x = {cut} is a stub until something feeds it again.")
    return p


rocket_feed_tied.__doc__ = rocket_feed.__doc__
STAGES = {"stone-link": stone_link, "stone-north": stone_north, "rocket-feed": rocket_feed_tied}


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    quiet = "-q" in sys.argv
    if not args:
        print(__doc__)
        return
    oil.register_sizes(oil.OIL_ITEMS)
    patch_built()
    if args[0] in ("all", "poles"):
        share_poles()
    bad = 0
    for name in (STAGES if args[0] == "all" else [a for a in args if a != "poles"]):
        p = STAGES[name]()
        if p.problems:
            print(f"{name}: cannot lay this out:\n  " + "\n  ".join(p.problems))
            bad += 1
            continue
        if not quiet:
            print(p.draw())
        print(p.save(), len(p.entities), "entities:", p.bill())
        bad += bool(oil.check([name]))
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
