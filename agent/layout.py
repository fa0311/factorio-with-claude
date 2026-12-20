"""Generate build plans from code instead of typing coordinates.

A `Plan` collects entities on the tile grid, refuses overlaps and anything that would stand
on water or on an existing entity (according to the local map, see world.py), and saves the
JSON that bin/build runs. Coordinates given to the helpers are whole tiles (the top-left
tile of the entity); the plan stores entity centres as the game wants them.

Building blocks:
  belt(points)                 a belt along a polyline of tiles, turning at the corners
  poles(points)                small poles along a polyline, one every `step` tiles
  mine_band(...)               electric drills on both sides of a belt across an ore patch
  furnace_row(...)             stone furnaces fed from an ore belt and a coal belt
"""
import json

from .paths import ROOT, write_atomic
from .world import World

PLANS = ROOT / "plans"
# Footprint (width, height) facing north of every item a plan may place, from the game's
# prototypes (tile_width, tile_height of each item's place_result, Factorio 2.1, base game).
# Vehicles, robots and rails are left out. An item not listed raises: a 1x1 default once let
# plans reserve a single tile for a 5x5 refinery.
SIZE = {
    "storage-tank": (3, 3), "splitter": (2, 1), "fast-splitter": (2, 1), "express-splitter": (2, 1),
    "loader": (1, 2), "fast-loader": (1, 2), "express-loader": (1, 2), "big-electric-pole": (2, 2),
    "substation": (2, 2), "pump": (1, 2), "train-stop": (2, 2), "roboport": (4, 4),
    "arithmetic-combinator": (1, 2), "decider-combinator": (1, 2), "selector-combinator": (1, 2),
    "power-switch": (2, 2), "boiler": (3, 2), "steam-engine": (3, 5), "solar-panel": (3, 3),
    "accumulator": (2, 2), "nuclear-reactor": (5, 5), "heat-exchanger": (3, 2),
    "steam-turbine": (3, 5), "burner-mining-drill": (2, 2), "electric-mining-drill": (3, 3),
    "pumpjack": (3, 3), "stone-furnace": (2, 2), "steel-furnace": (2, 2),
    "electric-furnace": (3, 3), "assembling-machine-1": (3, 3), "assembling-machine-2": (3, 3),
    "assembling-machine-3": (3, 3), "oil-refinery": (5, 5), "chemical-plant": (3, 3),
    "centrifuge": (3, 3), "lab": (3, 3), "beacon": (3, 3), "rocket-silo": (9, 9),
    "cargo-landing-pad": (8, 8), "radar": (3, 3), "gun-turret": (2, 2), "laser-turret": (2, 2),
    "flamethrower-turret": (2, 3), "artillery-turret": (3, 3), "electric-energy-interface": (2, 2),
    "burner-generator": (3, 5),
}
SIZE.update({item: (1, 1) for item in (
    "wooden-chest", "iron-chest", "steel-chest", "transport-belt", "fast-transport-belt",
    "express-transport-belt", "underground-belt", "fast-underground-belt",
    "express-underground-belt", "burner-inserter", "inserter", "long-handed-inserter",
    "fast-inserter", "bulk-inserter", "small-electric-pole", "medium-electric-pole", "pipe",
    "pipe-to-ground", "rail-signal", "rail-chain-signal", "active-provider-chest",
    "passive-provider-chest", "storage-chest", "buffer-chest", "requester-chest", "small-lamp",
    "constant-combinator", "programmable-speaker", "display-panel", "heat-pipe", "offshore-pump",
    "stone-wall", "gate", "land-mine", "linked-chest", "proxy-container", "bottomless-chest",
    "heat-interface", "lane-splitter", "linked-belt", "one-way-valve", "overflow-valve",
    "top-up-valve", "infinity-chest", "infinity-pipe", "simple-entity-with-force",
    "simple-entity-with-owner",
)})
# The rail family (agent/rail.py). Curves, signals and rolling stock are not w x h boxes:
# footprint() asks rail.cells for their tiles; the sizes here only keep Plan.size from raising.
RAIL_ITEMS = {"rail", "rail-signal", "rail-chain-signal", "train-stop", "locomotive", "cargo-wagon", "fluid-wagon"}
SIZE.update({"rail": (2, 2), "locomotive": (2, 6), "cargo-wagon": (2, 6), "fluid-wagon": (2, 6)})
BELTS = {"transport-belt", "underground-belt", "splitter"}
STEP = {"north": (0, -1), "south": (0, 1), "east": (1, 0), "west": (-1, 0)}
OPPOSITE = {"north": "south", "south": "north", "east": "west", "west": "east"}

# --- tiers ------------------------------------------------------------------------------------
# The user's rule (2026-12-20): no resources spent on weak items, and none on strong items where a
# weak one does the job. A tier is chosen by NEED:
#   belts       the lowest tier whose lane rate covers the planned flow (the generator knows it)
#   inserters   the lowest tier that meets the machine's need (the generator knows it)
#   poles       medium only where one replaces two or more small ones (the generator's layout)
#   assemblers  the best researched tier: fewer machines for the same input (save() does it)
#   furnaces    the best researched tier, but the generator sizes its columns by it: best_tier()
# Tier chains are drop-in replacements (the same footprint and role). Not chained: the electric
# furnace (3x3, no fuel), big poles and substations (2x2), bulk inserters, long-handed inserters.
TIER_CHAINS = (
    ("transport-belt", "fast-transport-belt", "express-transport-belt", "turbo-transport-belt"),
    ("underground-belt", "fast-underground-belt", "express-underground-belt", "turbo-underground-belt"),
    ("splitter", "fast-splitter", "express-splitter", "turbo-splitter"),
    ("inserter", "fast-inserter"),
    ("stone-furnace", "steel-furnace"),
    ("assembling-machine-1", "assembling-machine-2", "assembling-machine-3"),
    ("small-electric-pole", "medium-electric-pole"),
)
TIER = {name: (chain, k) for chain in TIER_CHAINS for k, name in enumerate(chain)}
# Tiles from an underground belt's entrance to its exit at most (prototype max_distance).
UG_REACH = {"underground-belt": 5, "fast-underground-belt": 7, "express-underground-belt": 9,
            "turbo-underground-belt": 11}
# Tiles a pole's wire reaches (prototype max_wire_distance); a connection takes the smaller of the two.
WIRE_REACH = {"small-electric-pole": 7.5, "medium-electric-pole": 9, "big-electric-pole": 30, "substation": 18}
for _chain in TIER_CHAINS:
    for _name in _chain:
        SIZE.setdefault(_name, SIZE[_chain[0]])


def base(item):
    """The first member of the item's tier chain (the item itself when it has none)."""
    return TIER[item][0][0] if item in TIER else item


def rank(item):
    return TIER[item][1] if item in TIER else 0


def same_family(a, b):
    return a == b or (a in TIER and b in TIER and TIER[a][0] is TIER[b][0])


def enabled_recipes(world):
    """{recipe} the force can craft, from the world's recipe table (empty when it has none)."""
    try:
        return {r for (r,) in world.db.execute("select name from recipe where enabled = 1")}
    except Exception:
        return set()


def best(item, enabled):
    """The best researched member of `item`'s chain at or above `item` (never a lower one)."""
    if item not in TIER:
        return item
    chain, k = TIER[item]
    for name in reversed(chain[k + 1:]):
        if name in enabled:
            return name
    return item


# Chains save() leaves alone: a furnace's tier sets the plates a minute, and a generator sizes its
# columns by it (furnaces per belt lane, ore per furnace), so the generator picks the tier:
# `best_tier("stone-furnace", world)`; bin/lint weak-tier reports a plan that did not.
SIZED = {"stone-furnace"}
# Chains save() upgrades to the best researched member by itself: the others are by need.
AUTO = {"assembling-machine-1"}


def best_tier(item, world=None):
    """The best researched member of `item`'s chain, from the world's recipe table."""
    return best(item, enabled_recipes(world or World()))


# Chains the builder cannot upgrade in place (build.py follows the prototypes' next_upgrade, and
# the small pole has none): what stands of them stays in the plan whatever the plan asks.
NO_UPGRADE = {"small-electric-pole"}


def tier_for(item, standing, enabled):
    """What a plan entity named `item` is saved as: the member of its family standing on its
    spot when that is at least as good (a standing yellow belt is not upgraded only because a
    plan was generated again) or cannot be upgraded in place, else the best researched one."""
    if standing and same_family(standing, item) and (rank(standing) >= rank(item) or base(item) in NO_UPGRADE):
        return standing
    if standing and same_family(standing, item):
        return item          # the generator asked for more than stands: the builder upgrades it
    return best(item, enabled)


def heading(a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    if dx and dy:
        raise ValueError(f"not a straight line: {a} -> {b}")
    return "east" if dx > 0 else "west" if dx < 0 else "south" if dy > 0 else "north"


class Plan:
    def __init__(self, name, description="", world=None, reserve=None, adopt=(), own=()):
        self.name, self.description = name, description
        self.world = world or World()
        self.entities = []
        self.phase = 0  # entities are saved in phase order, whatever order they were laid out in
        self.order = []
        self.tiles = {}  # tile -> index of the entity standing on it
        self.problems = []
        self.held = set()  # tiles kept free for a belt that a Net lays later
        # What already stands from the last version of this same plan is not in the way: a
        # plan can be generated again (and extended) while it is being built.
        # `own` names plans this one replaces piece for piece (a stage built ahead of it): what
        # stands of theirs counts the same.
        self.ignore = set()
        for mine in [PLANS / f"{n}.json" for n in (name, *own)]:
            if not mine.exists():
                continue
            for e in json.loads(mine.read_text(encoding="utf-8"))["entities"]:
                cells = self.footprint(e)
                # ...and a belt piece of ours where another kind belongs gets swapped by the builder.
                if all(same_family(self.world.solid.get(c), e["item"]) or
                       (base(e["item"]) in BELTS and base(self.world.solid.get(c)) in BELTS) for c in cells):
                    self.ignore.update(cells)
        # Players build by hand too. Inside an `adopt` box (x1, y1, x2, y2) whatever stands is
        # taken as part of this plan's ground: the plan is laid over it, matching pieces stay.
        for x1, y1, x2, y2 in adopt:
            self.ignore.update(c for c in self.world.solid
                               if x1 <= c[0] < x2 and y1 <= c[1] < y2 and c not in self.world.wild)
        # Other plans that are not (completely) built yet keep their ground.
        self.reserved = {}
        self.reserved_dir = {}   # tile -> (dir, ug) of another plan's belt there
        for path in sorted(PLANS.glob("*.json")):
            if path.stem == name or (reserve is not None and path.stem not in reserve):
                continue
            for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
                for c in self.footprint(e):
                    self.reserved[c] = (path.stem, e["item"])
                    if base(e["item"]) in BELTS:
                        self.reserved_dir[c] = (e.get("dir", "north"), e.get("ug"))

    def footprint(self, e):
        """The tiles a saved plan entity stands on."""
        if e["item"] in RAIL_ITEMS:
            from . import rail
            return rail.cells(e)
        w, h = self.size(e["item"], e.get("dir", "north"))
        x, y = round(e["x"] - w / 2), round(e["y"] - h / 2)
        return [(x + i, y + j) for i in range(w) for j in range(h)]

    def size(self, item, direction="north"):
        if item not in SIZE:
            raise ValueError(f"unknown item {item!r}: add its footprint to layout.SIZE")
        w, h = SIZE[item]
        return (h, w) if direction in ("east", "west") and w != h else (w, h)

    def add(self, item, x, y, optional=False, **extra):
        """Place `item` with its top-left tile at x,y. Returns False when the spot is taken,
        which is a problem for the plan unless the entity was `optional`."""
        w, h = self.size(item, extra.get("dir", "north"))
        cells = [(x + i, y + j) for i in range(w) for j in range(h)]
        if all(same_family(self.world.solid.get(c), item) and c not in self.tiles and c not in self.ignore for c in cells):
            # Already built (a stage regenerated after the fact): keep it in the plan.
            for c in cells:
                self.tiles[c] = len(self.entities)
            self.entities.append({"item": item, "x": x + w / 2, "y": y + h / 2, **extra})
            self.order.append(self.phase)
            return True
        if optional and not all(self._can(*c) for c in cells):
            return False
        for c in cells:
            if c in self.tiles:
                other = self.entities[self.tiles[c]]
                if other["item"] == item and w == h == 1 and (item not in BELTS or (
                        (other.get("dir", "north"), other.get("ug")) == (extra.get("dir", "north"), extra.get("ug")))):
                    return True  # the same pole, or the same belt the same way, twice: keep the first
                if other["item"] == item and w == h == 1:
                    self.problems.append(f"{item} at {x},{y} faces {extra.get('dir', 'north')}, "
                                         f"the plan lays it {other.get('dir', 'north')} already")
                    return False
                self.problems.append(f"{item} at {x},{y} overlaps {other['item']} in the plan")
                return False
            if not self.world.buildable(*c) and c not in self.ignore:
                standing = self.world.solid.get(c, "water")
                if extra.get("replace") and standing not in ("water",):
                    continue
                self.problems.append(f"{item} at {x},{y} is blocked by {standing}")
                return False
            if c in self.reserved and not extra.get("replace"):
                plan, other = self.reserved[c]
                if same_family(other, item) and w == h == 1 and (
                        base(item) not in BELTS or self.reserved_dir.get(c) == (extra.get("dir", "north"), extra.get("ug"))):
                    continue  # two plans lay the same pole, or the same belt the same way: fine
                if same_family(other, item) and w == h == 1:
                    self.problems.append(f"{item} at {x},{y} faces {extra.get('dir', 'north')}, "
                                         f"plan {plan} lays it {self.reserved_dir.get(c, ('north',))[0]}")
                    return False
                self.problems.append(f"{item} at {x},{y} is on the {other} of plan {plan}")
                return False
        for c in cells:
            self.tiles[c] = len(self.entities)
        self.entities.append({"item": item, "x": x + w / 2, "y": y + h / 2, **extra})
        self.order.append(self.phase)
        return True

    def belt(self, points, item="transport-belt", last=None):
        """A belt through the given tiles. `last` is the direction of the final tile
        (default: straight on)."""
        direction = None
        for a, b in zip(points, points[1:]):
            direction = heading(a, b)
            dx, dy = STEP[direction]
            x, y = a
            while (x, y) != tuple(b):
                self.add(item, x, y, dir=direction)
                x, y = x + dx, y + dy
        self.add(item, *points[-1], dir=last or direction)

    def route(self, a, b, last=None, avoid=(), reach=4, straight=False, dive_first=False):
        """A belt from tile a to tile b found by search: around everything that stands or
        is planned, preferring straight runs, diving under obstacles with underground
        belts where that is shorter (at most `reach` tiles covered). `avoid` is a set of
        tiles to keep off as well. The belt on b points to `last` (default: straight on).
        With `straight` the belt stays on the line from a to b and can only dive; the first
        tile is a plain belt (it may be fed from the side) unless `dive_first`.
        """
        import heapq
        a, b = tuple(a), tuple(b)
        avoid = set(avoid)
        ok = lambda t: t not in avoid and self._can(*t)
        if not (ok(a) and ok(b)):
            self.problems.append(f"belt route {a} -> {b}: an end is blocked")
            return
        lo = (min(a[0], b[0]) - 40, min(a[1], b[1]) - 40)
        hi = (max(a[0], b[0]) + 40, max(a[1], b[1]) + 40)
        only = heading(a, b) if straight and a != b else None
        # State: tile, heading we arrived with, may not dive from here (an exit, or the start).
        start = (a, only, not dive_first)
        best, prev, heap, goal, n = {start: 0}, {}, [(0, 0, start)], None, 0
        while heap:
            _, cost, node = heapq.heappop(heap)
            (x, y), came, exit_ = node
            if (x, y) == b:
                goal = node
                break
            if cost > best[node]:
                continue
            moves = []
            for d, (dx, dy) in STEP.items():
                if (only and d != only) or (came and (d == OPPOSITE[came] or (exit_ and d != came))):
                    continue
                to = (x + dx, y + dy)
                if ok(to):
                    moves.append(((to, d, False), 1 + (0.6 if came and d != came else 0), False))
                if d == came and not exit_:
                    for gap in range(1, reach + 1):
                        if self._underground_on_axis((x + dx * gap, y + dy * gap), d):
                            break   # the game would pair our entrance with that one instead
                        to = (x + dx * (gap + 1), y + dy * (gap + 1))
                        if ok(to) and to != b:  # the last tile is a plain belt: it may have to turn
                            moves.append(((to, d, True), 6 + gap, True))
            for nxt, step, under in moves:
                t = nxt[0]
                if not (lo[0] <= t[0] <= hi[0] and lo[1] <= t[1] <= hi[1]):
                    continue
                c = cost + step
                if c < best.get(nxt, 1e9):
                    best[nxt], prev[nxt] = c, (node, under)
                    n += 1
                    heapq.heappush(heap, (c + abs(t[0] - b[0]) + abs(t[1] - b[1]), c, nxt))
        if goal is None:
            self.problems.append(f"no belt route from {a} to {b}")
            return
        chain, node = [], goal
        while node in prev:
            parent, under = prev[node]
            chain.append((parent, node, under))
            node = parent
        for parent, node, under in reversed(chain):
            tile, d = parent[0], node[1]
            if under:
                self.add("underground-belt", *tile, dir=d, ug="input")
                self.add("underground-belt", *node[0], dir=d, ug="output")
            elif not parent[2] or parent == start:
                self.add("transport-belt", *tile, dir=d)
        if not goal[2]:
            self.add("transport-belt", *b, dir=last or goal[1] or "north")

    def _underground_on_axis(self, t, d):
        """An underground belt on tile t (standing, in another plan or in this one) that runs
        along d's axis. A standing one counts whatever its direction (World keeps none)."""
        axis = (d, OPPOSITE[d])
        if base(self.world.solid.get(t)) == "underground-belt":
            return True
        if base(self.reserved.get(t, ("", ""))[1]) == "underground-belt" and self.reserved_dir.get(t, ("north",))[0] in axis:
            return True
        if t in self.tiles:
            e = self.entities[self.tiles[t]]
            return e["item"] == "underground-belt" and e.get("dir", "north") in axis
        return False

    def poles(self, points, step=7, item="small-electric-pole"):
        """Poles from the first point to the last, close enough to stay wired."""
        self.add(item, *points[0])
        for a, b in zip(points, points[1:]):
            dx, dy = STEP[heading(a, b)]
            length = abs(b[0] - a[0]) + abs(b[1] - a[1])
            at = 0
            while at < length:
                prev = at
                at = min(at + step, length)
                x, y = a[0] + dx * at, a[1] + dy * at
                # Step back until the tile is free, never further than the wire allows and never
                # back to the last pole: at the segment's end that looped for ever when the end
                # tile was taken (coal-nw-1 never finished, 2026-12-20).
                tries = 0
                while not self._can(x, y) and tries < 3 and at - 1 > prev:
                    at -= 1
                    tries += 1
                    x, y = a[0] + dx * at, a[1] + dy * at
                self.add(item, x, y)

    def wire(self, a, b, reach=7, item="small-electric-pole"):
        """Poles from tile a to tile b along rows and columns, around whatever stands in
        the way, using as few poles as possible. Both ends get a pole."""
        import heapq
        a, b = tuple(a), tuple(b)
        have = lambda t: (same_family(self.world.solid.get(t), item) or same_family(self.reserved.get(t, ("", ""))[1], item)
                          or (t in self.tiles and self.entities[self.tiles[t]]["item"] == item))
        ok = lambda t: t == a or t == b or self._can(*t) or have(t)
        best, prev, heap = {a: 0}, {}, [(0, a)]
        while heap:
            cost, at = heapq.heappop(heap)
            if at == b:
                break
            if cost > best[at]:
                continue
            for d, (dx, dy) in STEP.items():
                for n in range(reach, 0, -1):
                    to = (at[0] + dx * n, at[1] + dy * n)
                    if not ok(to):
                        continue
                    turn = 0.1 if at in prev and prev[at][1] != d else 0
                    c = cost + (0.05 if have(to) else 1) + turn + (reach - n) * 0.001  # reuse poles
                    if c < best.get(to, 1e9) and abs(to[0] - b[0]) + abs(to[1] - b[1]) < 400:
                        best[to], prev[to] = c, (at, d)
                        heapq.heappush(heap, (c, to))
        if b not in prev and a != b:
            self.problems.append(f"no pole route from {a} to {b}")
            return
        chain, at = [b], b
        while at != a:
            at = prev[at][0]
            chain.append(at)
        there = self.world.solid.get(b) or self.reserved.get(b, ("", ""))[1]
        if b != a and there != item and there in WIRE_REACH and item in WIRE_REACH:
            # The far end is a pole of another kind that stands or is planned (a bastion's medium
            # pole wired to coal-nw-mine's small pole laid a medium pole on top of it, 2026-12-20):
            # that pole is the end; none is laid on it when the last hop is within both reaches.
            hop = abs(chain[1][0] - b[0]) + abs(chain[1][1] - b[1])
            if hop <= min(WIRE_REACH[there], WIRE_REACH[item]):
                chain = chain[1:]
        for t in reversed(chain):
            # A pole another plan lays on the way is laid by this plan too (the same pole in two
            # plans is one pole): the line then carries power whichever of the two is built first
            # (bin/integrate power found plans that hung on a pole line nobody had built yet).
            if self._can(*t) or same_family(self.world.solid.get(t), item) or same_family(self.reserved.get(t, ("", ""))[1], item):
                self.add(item, *t)

    def _can(self, x, y):
        return ((x, y) not in self.tiles and (x, y) not in self.reserved and (x, y) not in self.held
                and (self.world.buildable(x, y) or (x, y) in self.ignore))

    # --- mining ---------------------------------------------------------------------------

    def mine_band(self, ore, belt_y, x1, x2, flow="east", min_ore=8):
        """Drills above and below a belt on row belt_y, between x1 and x2.

        Seven tiles per unit: two drills side by side, then a column for the pole that
        powers the four drills around it. Drills with too little ore under them are left
        out. Returns the number of drills and the tile where the belt ends.
        """
        count = 0
        units = range(x1, x2 - 5, 7)
        first = last = None
        for ux in units:
            placed = False
            for dx in (0, 3):
                for dy, facing in ((-3, "south"), (1, "north")):
                    x, y = ux + dx, belt_y + dy
                    area = [self.world.ore.get((x + i, y + j), ("",))[0] for i in range(-1, 4) for j in range(-1, 4)]
                    under = area.count(ore)
                    mixed = any(name and name != ore for name in area)  # would put two ores on one belt
                    if under >= min_ore and not mixed and self.add("electric-mining-drill", x, y, optional=True, dir=facing):
                        count += 1
                        placed = True
            if placed:
                first = ux if first is None else first
                last = ux
                self.add("small-electric-pole", ux - 1, belt_y - 1, optional=True)
                self.add("small-electric-pole", ux + 6, belt_y - 1, optional=True)
        if first is None:
            return 0, None
        a, b = (first, belt_y), (last + 5, belt_y)
        self.belt([a, b] if flow == "east" else [b, a])
        return count, (b if flow == "east" else a)

    # --- smelting -------------------------------------------------------------------------

    def furnace_row(self, x, y, units, ore_from="west", coal_from="east", plates_to="east",
                    furnace="stone-furnace"):
        """Furnaces in a row, two per five-tile unit, starting at tile x. Seven rows deep:

            y      coal belt
            y+1    ore belt
            y+2    inserter (ore) and long-handed inserter (coal) per furnace
            y+3,4  furnaces
            y+5    inserter taking the plates out
            y+6    plate belt

        The fifth column of each unit carries the two poles. Returns the row's ends:
        {"ore": tile where ore must arrive, "coal": ..., "plates": tile where plates leave}.
        """
        width = units * 5
        left, right = x, x + width - 1
        self.add("small-electric-pole", x - 1, y + 2)
        self.add("small-electric-pole", x - 1, y + 5)
        for u in range(units):
            ux = x + u * 5
            for fx in (ux, ux + 2):
                self.add(furnace, fx, y + 3)
                self.add("inserter", fx, y + 2, drop="south")
                self.add("inserter", fx, y + 5, drop="south")
                self.add("long-handed-inserter", fx + 1, y + 2, drop="south")
            self.add("small-electric-pole", ux + 4, y + 2)
            self.add("small-electric-pole", ux + 4, y + 5)
        ends = {"west": left, "east": right}
        ore_a, ore_b = ends[ore_from], ends[OPPOSITE[ore_from]]
        self.belt([(ore_a, y + 1), (ore_b, y + 1)])
        coal_a, coal_b = ends[coal_from], ends[OPPOSITE[coal_from]]
        self.belt([(coal_a, y), (coal_b, y)])
        out_b = ends[plates_to]
        self.belt([(ends[OPPOSITE[plates_to]], y + 6), (out_b, y + 6)])
        return {"ore": (ore_a, y + 1), "coal": (coal_a, y), "plates": (out_b, y + 6)}

    # --- production -----------------------------------------------------------------------

    def machine_row(self, x, y, n, machine="assembling-machine-1", recipe=None, lanes=None,
                    near="inserter", far="long-handed-inserter", double=()):
        """n machines side by side with up to four belts along them. Nine rows deep:

            y      N2  far north belt    (reached by long-handed inserters)
            y+1    N1  near north belt
            y+2    inserters and one pole per machine
            y+3..5 machines (three tall; with two-tall furnaces the rows below move up by one)
            y+6    inserters and poles
            y+7    S1  near south belt
            y+8    S2  far south belt

        `lanes` says what each belt carries: {"N1": ("in", "iron-plate"), "S1": ("out",
        "iron-gear-wheel"), ...}. The machines and inserters are placed now; the belts are
        only kept free, and laid when a Net runs through the row. Returns a Row.

        Options (all off by default; a single inserter moves about 50 items a minute, which is
        what limits most rows, see bin/ratio factory):
          near, far   the inserter items for the near belts (N1, S1) and the far ones (N2, S2):
                      near="fast-inserter" once it is researched (where plain inserters
                      stand already, the builder upgrades them in place)
          double      near belts that get a second inserter per machine, e.g. ("N1", "S1"). It
                      stands where the far belt's inserter would, so that side's far belt
                      must be unused
        """
        lanes = lanes or {}
        width = n * 3
        h = self.size(machine)[1]  # furnaces are two tall: the south rows move up
        south = y + 3 + h
        rows = {"N2": y, "N1": y + 1, "S1": south + 1, "S2": south + 2}
        for lane in double:
            if lane not in ("N1", "S1") or lane not in lanes or lane[0] + "2" in lanes:
                self.problems.append(f"machine row at {x},{y}: cannot double {lane} "
                                     f"(it must be a used near belt whose far belt is unused)")
        for i in range(n):
            mx = x + i * 3
            extra = {"recipe": recipe} if recipe and machine.startswith("assembling") else {}
            self.add(machine, mx, y + 3, **extra)
            for side, slot_y, toward in (("N", y + 2, "south"), ("S", south, "north")):
                used = False
                for k, (lane, item) in enumerate(((side + "1", near), (side + "2", far))):
                    if lane in lanes:
                        drop = toward if lanes[lane][0] == "in" else OPPOSITE[toward]
                        self.add(item, mx + k, slot_y, drop=drop)
                        used = True
                        if lane in double:
                            self.add(near, mx + 1, slot_y, drop=drop)
                if used or side == "N":
                    self.add("small-electric-pole", mx + 2, slot_y)
        for lane in lanes:
            self.held.update((x + i, rows[lane]) for i in range(width))
        return Row(self, x, width, {lane: (rows[lane], *spec) for lane, spec in lanes.items()})

    # --- output ---------------------------------------------------------------------------

    tiers = True   # save() names assemblers by the best researched tier (AUTO); the rest by need

    def standing_at(self, e):
        """The one entity name standing on all of a plan entity's tiles, else None."""
        names = {self.world.solid.get(c) for c in self.footprint(e)}
        return names.pop() if len(names) == 1 else None

    def apply_tiers(self, enabled=None, force=None):
        """Rename the entities of a tier chain to the tier they are built in (layout.tier_for).
        Both ends of an underground belt get one tier: ends of two tiers do not connect.
        `force(entity)`: a tier name (a generator's choice by need) or True (the best researched
        one) that the entity gets whatever lower tier stands (the builder upgrades it)."""
        enabled = enabled_recipes(self.world) if enabled is None else enabled
        ents = self.entities
        ug = {}
        for i, e in enumerate(ents):
            if base(e["item"]) == "underground-belt":
                ug[(int(e["x"] // 1), int(e["y"] // 1))] = i
        partner = {}
        for t, i in ug.items():
            e = ents[i]
            if e.get("ug") != "input":
                continue
            d = e.get("dir", "north")
            dx, dy = STEP[d]
            for k in range(1, 12):
                j = ug.get((t[0] + dx * k, t[1] + dy * k))
                if j is not None and ents[j].get("dir", "north") == d:
                    if ents[j].get("ug") == "output":
                        partner[i], partner[j] = j, i
                    break
        done = set()
        for i, e in enumerate(ents):
            if i in done or e["item"] not in TIER:
                continue
            if base(e["item"]) not in AUTO and not (force and force(e)):
                continue
            group = [i] + ([partner[i]] if i in partner else [])
            asked = [force(ents[m]) for m in group] if force else []
            # a tier name counts by its rank (fast-transport-belt asks fast-underground-belt of an underground)
            asked = [rank(a) if isinstance(a, str) else rank(best(ents[m]["item"], enabled))
                     for m, a in zip(group, asked) if a]
            if asked and base(e["item"]) not in NO_UPGRADE:
                chain = TIER[e["item"]][0]
                top = chain[min(max(asked), len(chain) - 1)]
                names = []
                for m in group:
                    here = self.standing_at(ents[m])
                    keep = here if here and same_family(here, top) and rank(here) >= rank(top) else None
                    names.append(keep or (top if rank(top) >= rank(ents[m]["item"]) else ents[m]["item"]))
                stood = []
            else:
                names = [tier_for(ents[m]["item"], self.standing_at(ents[m]), enabled) for m in group]
                stood = [n for m, n in zip(group, names) if self.standing_at(ents[m]) == n]
            name = stood[0] if stood else max(names, key=rank)
            for m in group:
                ents[m]["item"] = name
                done.add(m)
        return self

    def bill(self):
        out = {}
        for e in self.entities:
            out[e["item"]] = out.get(e["item"], 0) + 1
        return out

    def save(self, **meta):
        """Write plans/NAME.json in one step (readers never see half a file). `meta` adds
        top-level keys (for example replaces=[...], defense={...}) after the description."""
        if self.problems:
            raise SystemExit(f"{self.name}: cannot lay this out:\n  " + "\n  ".join(self.problems))
        if self.tiers:
            self.apply_tiers()
        PLANS.mkdir(exist_ok=True)
        path = PLANS / f"{self.name}.json"
        ranked = sorted(range(len(self.entities)), key=lambda i: self.order[i])
        lines = ",\n".join("  " + json.dumps(self.entities[i], ensure_ascii=False) for i in ranked)
        extra = "".join(' %s: %s,\n' % (json.dumps(k), json.dumps(v, ensure_ascii=False)) for k, v in meta.items())
        return write_atomic(path, '{\n "name": %s,\n "description": %s,\n%s "entities": [\n%s\n ]\n}\n' % (
            json.dumps(self.name), json.dumps(self.description, ensure_ascii=False), extra, lines))

    def draw(self, margin=2):
        glyph = {"transport-belt": {"north": "^", "south": "v", "east": ">", "west": "<"},
                 "underground-belt": "u", "splitter": "S",
                 "electric-mining-drill": "D", "stone-furnace": "F", "inserter": "i",
                 "long-handed-inserter": "l", "small-electric-pole": "+", "wooden-chest": "c",
                 "iron-chest": "c", "steam-engine": "E", "boiler": "B", "assembling-machine-1": "A",
                 "assembling-machine-2": "A", "lab": "L", "pipe": "=", "offshore-pump": "P"}
        marks = {}
        for cell, i in self.tiles.items():
            e = self.entities[i]
            g = glyph.get(e["item"], "?")
            marks[cell] = g[e.get("dir", "north")] if isinstance(g, dict) else g
        xs, ys = [c[0] for c in marks], [c[1] for c in marks]
        return self.world.draw(int(min(xs)) - margin, int(min(ys)) - margin, int(max(xs)) + margin + 1, int(max(ys)) + margin + 1, marks)


class Row:
    """The belts of a machine row, waiting to be connected (see Plan.machine_row)."""

    def __init__(self, plan, x, width, lanes):
        self.plan, self.x, self.width, self.lanes = plan, x, width, lanes

    def lane(self, item, kind):
        for name, (y, k, carried) in self.lanes.items():
            if carried == item and k == kind:
                return name, y
        raise KeyError(f"row at {self.x} has no {kind} belt for {item}")


class Bus:
    """A main bus: one belt per item, three tiles apart, running north; production rows
    hang off its west side, one band of twelve tiles after another.

    A row takes an item by a splitter on that item's lane; the branch turns west and dives
    under the lanes in its way (the two free tiles between lanes are where it surfaces).
    What a row makes runs east along the row and starts a new lane on the bus's east edge.
    Every lane gets a chest filled by an inserter, so builders can fetch any bus item, and
    each band has a line of poles across the bus.

    Where the chest stands decides who is served first. By default (`depot="start"`) it is
    next to where the lane starts, upstream of every row: the chest fills before the rows get
    anything. With `depot="tail"` it stands at the west end of the belt of the last row that
    taps the lane, behind that row's machines: every row on the lane is served first and the
    chest gets what they leave. With `depot="end"` it stands beside the lane just past the
    last tap; that serves the rows first only if the tap's splitter has output priority
    (see finish). Both are placed by `finish()`, which must be called after the last row.
    """
    TAIL = 2  # machines a row can still grow west before a tail depot is in its way
    PITCH, BAND, FAR = 3, 12, 400
    STOCK = 8  # stacks a depot chest takes before its inserter stops

    def __init__(self, plan, x, top, row_east):
        self.p, self.next_x, self.top, self.row_east = plan, x, top, row_east
        self.lanes = {}   # item -> [x, y of the next tile north]
        self.bands = 0
        self.depots = []  # (item, chest tile)
        self.taps = {}    # item -> [(row of the branch, top of its band, the Row)], south to north
        self.late = []    # depots placed by finish(): (item, stacks, inserters, fallback row, "tail" or "end")

    def lane(self, item, start):
        """Register a lane whose first belt is at (x, start); returns x."""
        x = self.next_x
        self.next_x += self.PITCH
        self.p.held.update((x, y) for y in range(start - self.FAR, start))
        self.p.held.discard((x, start))
        self.p.add("transport-belt", x, start, dir="north")
        self.lanes[item] = [x, start - 1]
        return x

    def extend(self, item, to):
        """Lay the lane north up to row `to` (inclusive)."""
        x, head = self.lanes[item]
        if to > head:
            return
        self.p.held.difference_update((x, y) for y in range(to, head + 1))
        self.p.route((x, head), (x, to), straight=True, dive_first=True)
        self.lanes[item][1] = to - 1

    def depot(self, item, y, stock=None):
        """A chest beside the lane at row y, filled by an inserter."""
        x = self.lanes[item][0]
        self.extend(item, y - 1)
        self.p.add("inserter", x - 1, y, drop="west")
        self.p.add("iron-chest", x - 2, y, bar=stock or self.STOCK)
        # Builders stand in the gap between this band and the one south of it.
        self.depots.append({"item": item, "chest": [x - 1.5, y + 0.5], "stand": [x - 1.5, y + 5.5]})

    def depot_late(self, item, stock=None, inserters=1, fallback=None, where="tail"):
        """A depot for `item` that the rows on its lane are served before (placed by
        finish()): `where` is "tail" (behind the machines of the last row that taps the lane)
        or "end" (beside the lane past the last tap). `inserters` is how many chests with an
        inserter each (at most 2 for "end"); `fallback` is the row for a plain depot() in
        case no row taps the lane at all."""
        self.late.append((item, stock, inserters, fallback, where))

    def tap(self, item, line_y, row, band=None):
        """Split `item` off its lane and run it west along row line_y through `row`.
        `band` is the top of the band the row belongs to (default: worked out from line_y)."""
        p = self.p
        x = self.lanes[item][0]
        self.extend(item, line_y + 2)
        p.held.discard((x, line_y + 1))
        p.add("splitter", x - 1, line_y + 1, dir="north")
        self.lanes[item][1] = line_y
        p.held.difference_update((row.x + i, line_y) for i in range(row.width))
        p.route((x - 1, line_y), (row.x, line_y), last="west", straight=True)
        if band is None:
            band = self.top - self.BAND * ((self.top + self.BAND - 1 - line_y) // self.BAND)
        self.taps.setdefault(item, []).append((line_y, band, row))

    def row(self, recipe, n, inputs, output=None, machine="assembling-machine-1", stock=None, *,
            depot="start", near="inserter", far="long-handed-inserter", double=(),
            both_sides=False, feeder=None):
        """One band: n machines making `recipe` from `inputs` ({"N1": item, ...}), their
        product (if `output` is true) going onto a new lane. `stock` is how many stacks the
        lane's depot chest holds for the builders (0: no depot). Returns the band's top row.

        Options, all off by default (bin/ratio factory shows what each is worth):
          depot="tail"  the product's depot goes behind the last row that taps its lane
          depot="end"   ...or beside the lane past its last tap, instead of beside its start:
                        the rows are served before the chest (see the class; needs finish())
          near, far, double   see Plan.machine_row: other inserters, a second inserter on a
                        near belt
          both_sides    the product leaves on S1 and S2 (an inserter each per machine); S1
                        joins S2 from the side at the row's east end, so the lane carries
                        items on both sides of the belt. The inputs must be on N1/N2
          feeder        direct insertion: {"recipe": r, "inputs": {"N1": item, ...},
                        "machine": m, "double": (...), "inserters": 1 or 2}. A second line of
                        n machines making r stands north of the row and hands its product
                        straight to the machine below; r never touches the bus. The block is
                        two bands tall, and the row's own belts must be S1/S2
        """
        if feeder:
            return self._fed_row(recipe, n, inputs, output, machine, stock, depot, near, far, double, feeder)
        p = self.p
        y = self.top - self.BAND * self.bands
        self.bands += 1
        p.phase = self.bands
        lanes = {lane: ("in", item) for lane, item in inputs.items()}
        out_lane = next(l for l in ("S1", "N1", "S2", "N2") if l not in lanes) if output else None
        if output:
            lanes[out_lane] = ("out", output)
        if both_sides:
            if not output or "S1" in inputs or "S2" in inputs:
                p.problems.append(f"row {recipe}: both_sides needs a product and S1, S2 free")
                both_sides = False
            else:
                lanes["S2"] = ("out", output)
        row = p.machine_row(self.row_east - 3 * n + 1, y, n, machine, recipe, lanes,
                            near=near, far=far, double=double)
        for lane, item in inputs.items():
            self.tap(item, row.lanes[lane][0], row, band=y)
        if output:
            self._product(row, out_lane, output, stock, depot, y, "S2" if both_sides else None)
        self._poles(y)
        return y

    def _product(self, row, out_lane, output, stock, depot, y, second=None):
        """The row's product belt east to a new lane, and the lane's depot."""
        p = self.p
        line = row.lanes[second or out_lane][0]
        x = self.next_x
        if second:
            # S1 runs one tile past the row and turns south onto S2: side-loading puts it on
            # S2's north side; the long-handed inserters fill the south side.
            s1 = row.lanes[out_lane][0]
            p.held.difference_update((row.x + i, s1) for i in range(row.width))
            east = row.x + row.width
            p.belt([(row.x, s1), (east, s1)], last="south")
            p.held.difference_update((row.x + i, line) for i in range(row.width))
            p.belt([(row.x, line), (east - 1, line)])
            p.route((east, line), (x - 1, line), straight=True)   # a plain belt where S1 joins
        else:
            p.held.difference_update((row.x + i, line) for i in range(row.width))
            p.route((row.x, line), (x - 1, line), straight=True)
        self.lane(output, line)
        if stock != 0:
            if depot in ("tail", "end"):
                self.depot_late(output, stock, fallback=y + 5, where=depot)
            else:
                self.depot(output, y + 5, stock)

    def _poles(self, y):
        """Poles across the bus on the band's middle row, and one further north to link bands."""
        first = min(l[0] for l in self.lanes.values())
        for lx, _ in self.lanes.values():
            self.p.add("small-electric-pole", lx - 1, y + 4)
        self.p.add("small-electric-pole", first - 1, y - 2)

    def _fed_row(self, recipe, n, inputs, output, machine, stock, depot, near, far, double, feeder):
        """Two lines of machines, the northern one feeding the southern one directly:

            y      N2 } belts of the feeder machines
            y+1    N1 }
            y+2    inserters, poles
            y+3..5 feeder machines
            y+6    one or two inserters per pair, handing the feeder's product down; poles
            y+7..9 the row's machines
            y+10   inserters, poles
            y+11   S1 } belts of the row: its other inputs and its product
            y+12   S2 }
        """
        p = self.p
        self.bands += 2
        y = self.top - self.BAND * (self.bands - 1)   # the block starts at the top of its northern band
        p.phase = self.bands
        f_inputs = feeder["inputs"]
        if any(l[0] != "N" for l in f_inputs) or any(l[0] != "S" for l in inputs):
            p.problems.append(f"row {recipe}: with a feeder, the feeder's belts are N1/N2 and the row's S1/S2")
            return y
        x = self.row_east - 3 * n + 1
        upper = p.machine_row(x, y, n, feeder.get("machine", machine), feeder["recipe"],
                              {lane: ("in", item) for lane, item in f_inputs.items()},
                              near=near, far=far, double=feeder.get("double", ()))
        lanes = {lane: ("in", item) for lane, item in inputs.items()}
        out_lane = next((l for l in ("S1", "S2") if l not in lanes), None) if output else None
        if output and not out_lane:
            p.problems.append(f"row {recipe}: no free south belt for the product")
            return y
        if output:
            lanes[out_lane] = ("out", output)
        lower = p.machine_row(x, y + 4, n, machine, recipe, lanes, near=near, far=far, double=double)
        for i in range(n):
            for k in range(feeder.get("inserters", 2)):
                p.add(near, x + 3 * i + k, y + 6, drop="south")
        for lane, item in f_inputs.items():
            self.tap(item, upper.lanes[lane][0], upper, band=y)
        for lane, item in inputs.items():
            self.tap(item, lower.lanes[lane][0], lower, band=y + 4)
        if output:
            self._product(lower, out_lane, output, stock, depot, y + 4)
        for dy in (4, 10, 16):
            for lx, _ in self.lanes.values():
                p.add("small-electric-pole", lx - 1, y + dy)
        p.add("small-electric-pole", min(l[0] for l in self.lanes.values()) - 1, y - 2)
        return y

    def finish(self, priority=True, phase=None):
        """Place the depots asked for with depot="tail" / "end" / depot_late(). Call it once,
        after the last row. `phase` is the build phase of what it adds (default: the phase
        of the last row).

        "tail": the belt of the last row that taps the lane goes on west for TAIL machine
        widths (the row can still grow that far) and ends at an inserter and a chest; more
        chests stand along the outer side of that stretch. Every machine on the lane picks
        before the chest does, with plain splitters.

        "end": the lane is laid a few tiles past its last tap and the chest takes from that
        stretch. With `priority` the last tap's splitter is marked `"priority": "left"`
        (output priority to the row's branch; the builder must set it), which makes "rows
        first" exact; without it the chest gets up to half of what reaches the last tap.
        The chest stands in the free rows north of the band for a tap on N1/N2, beside the
        band's machines for a tap on S1/S2."""
        p = self.p
        if phase is not None:
            p.phase = phase
        for item, stock, inserters, fallback, where in self.late:
            x = self.lanes[item][0]
            taps = self.taps.get(item)
            if not taps:
                if fallback is not None:
                    self.depot(item, fallback, stock)
                continue
            line, top, row = min(taps, key=lambda t: t[0])   # the northernmost tap
            bar = stock or self.STOCK
            if where == "tail":
                north = line <= top + 1
                out = -1 if north else 1                 # the side away from the machines
                slot = top + 2 if north else top + 6     # the row's inserter-and-pole row on that side
                end = row.x - 3 * self.TAIL
                p.belt([(row.x - 1, line), (end, line)])
                p.add("small-electric-pole", row.x - 4, slot)   # where the next machines' poles go
                p.add("small-electric-pole", end - 1, slot)
                p.add("inserter", end - 1, line, drop="west")
                p.add("iron-chest", end - 2, line, bar=bar)
                self.depots.append({"item": item, "chest": [end - 1.5, line + 0.5], "stand": [end - 1.5, line + 2 * out + 0.5]})
                for j in range(inserters - 1):          # along the outer side, from the west end
                    if j == 0:
                        p.add("small-electric-pole", end - 1, line + out)
                    p.add("inserter", end + j, line + out, drop="north" if north else "south")
                    p.add("iron-chest", end + j, line + 2 * out, bar=bar)
                    self.depots.append({"item": item, "chest": [end + j + 0.5, line + 2 * out + 0.5],
                                        "stand": [end + j + 0.5, line + 3 * out + 0.5]})
                continue
            if line != self.lanes[item][1]:
                p.problems.append(f"depot for {item}: its lane was laid on past the last tap")
                continue
            if line <= top + 1:     # the free rows between this band and the next one north
                rows_, pole, stand = [top - 1, top - 3], top - 2, top - 1.5
            else:                   # beside the machines, where depot() puts chests as well
                rows_, pole, stand = [top + 5, top + 3], top + 4, top + 10.5
            rows_ = rows_[:max(1, min(inserters, 2))]
            self.extend(item, min(rows_))
            p.add("small-electric-pole", x - 1, pole)
            for r in rows_:
                p.add("inserter", x - 1, r, drop="west")
                p.add("iron-chest", x - 2, r, bar=bar)
                self.depots.append({"item": item, "chest": [x - 1.5, r + 0.5], "stand": [x - 1.5, stand]})
            if priority:
                at = p.tiles.get((x - 1, line + 1))
                if at is not None and p.entities[at]["item"] == "splitter":
                    p.entities[at]["priority"] = "left"
        self.late = []
