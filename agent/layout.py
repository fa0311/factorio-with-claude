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

from .paths import ROOT
from .world import World

PLANS = ROOT / "plans"
SIZE = {
    "electric-mining-drill": (3, 3), "stone-furnace": (2, 2), "steel-furnace": (2, 2),
    "assembling-machine-1": (3, 3), "assembling-machine-2": (3, 3), "lab": (3, 3),
    "steam-engine": (3, 5), "boiler": (3, 2), "splitter": (2, 1), "gun-turret": (2, 2), "radar": (3, 3),
}
BELTS = {"transport-belt", "underground-belt", "splitter"}
STEP = {"north": (0, -1), "south": (0, 1), "east": (1, 0), "west": (-1, 0)}
OPPOSITE = {"north": "south", "south": "north", "east": "west", "west": "east"}


def heading(a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    if dx and dy:
        raise ValueError(f"not a straight line: {a} -> {b}")
    return "east" if dx > 0 else "west" if dx < 0 else "south" if dy > 0 else "north"


class Plan:
    def __init__(self, name, description="", world=None, reserve=None, adopt=()):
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
        self.ignore = set()
        mine = PLANS / f"{name}.json"
        if mine.exists():
            for e in json.loads(mine.read_text(encoding="utf-8"))["entities"]:
                w, h = self.size(e["item"], e.get("dir", "north"))
                x, y = round(e["x"] - w / 2), round(e["y"] - h / 2)
                cells = [(x + i, y + j) for i in range(w) for j in range(h)]
                # ...and a belt piece of ours where another kind belongs gets swapped by the builder.
                if all(self.world.solid.get(c) == e["item"] or
                       (e["item"] in BELTS and self.world.solid.get(c) in BELTS) for c in cells):
                    self.ignore.update(cells)
        # Players build by hand too. Inside an `adopt` box (x1, y1, x2, y2) whatever stands is
        # taken as part of this plan's ground: the plan is laid over it, matching pieces stay.
        for x1, y1, x2, y2 in adopt:
            self.ignore.update(c for c in self.world.solid
                               if x1 <= c[0] < x2 and y1 <= c[1] < y2 and c not in self.world.wild)
        # Other plans that are not (completely) built yet keep their ground.
        self.reserved = {}
        for path in sorted(PLANS.glob("*.json")):
            if path.stem == name or (reserve is not None and path.stem not in reserve):
                continue
            for e in json.loads(path.read_text(encoding="utf-8"))["entities"]:
                w, h = self.size(e["item"], e.get("dir", "north"))
                x, y = round(e["x"] - w / 2), round(e["y"] - h / 2)
                for i in range(w):
                    for j in range(h):
                        self.reserved[(x + i, y + j)] = (path.stem, e["item"])

    def size(self, item, direction="north"):
        w, h = SIZE.get(item, (1, 1))
        return (h, w) if direction in ("east", "west") and w != h else (w, h)

    def add(self, item, x, y, optional=False, **extra):
        """Place `item` with its top-left tile at x,y. Returns False when the spot is taken,
        which is a problem for the plan unless the entity was `optional`."""
        w, h = self.size(item, extra.get("dir", "north"))
        cells = [(x + i, y + j) for i in range(w) for j in range(h)]
        if all(self.world.solid.get(c) == item and c not in self.tiles and c not in self.ignore for c in cells):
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
                if other["item"] == item and w == h == 1:
                    return True  # the same belt or pole twice: keep the first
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
                if other == item and w == h == 1:
                    continue  # two plans lay the same belt or pole: fine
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
            self.add("transport-belt", *b, dir=last or goal[1])

    def poles(self, points, step=7, item="small-electric-pole"):
        """Poles from the first point to the last, close enough to stay wired."""
        self.add(item, *points[0])
        for a, b in zip(points, points[1:]):
            dx, dy = STEP[heading(a, b)]
            length = abs(b[0] - a[0]) + abs(b[1] - a[1])
            at = 0
            while at < length:
                at = min(at + step, length)
                x, y = a[0] + dx * at, a[1] + dy * at
                # Step back until the tile is free, never further than the wire allows.
                tries = 0
                while not self._can(x, y) and tries < 3:
                    at -= 1
                    tries += 1
                    x, y = a[0] + dx * at, a[1] + dy * at
                self.add(item, x, y)

    def wire(self, a, b, reach=7, item="small-electric-pole"):
        """Poles from tile a to tile b along rows and columns, around whatever stands in
        the way, using as few poles as possible. Both ends get a pole."""
        import heapq
        a, b = tuple(a), tuple(b)
        have = lambda t: (self.world.solid.get(t) == item or self.reserved.get(t, ("", ""))[1] == item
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
        for t in reversed(chain):
            if self._can(*t) or self.world.solid.get(t) == item:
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

    def machine_row(self, x, y, n, machine="assembling-machine-1", recipe=None, lanes=None):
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
        """
        lanes = lanes or {}
        width = n * 3
        h = SIZE.get(machine, (1, 1))[1]  # furnaces are two tall: the south rows move up
        south = y + 3 + h
        rows = {"N2": y, "N1": y + 1, "S1": south + 1, "S2": south + 2}
        for i in range(n):
            mx = x + i * 3
            extra = {"recipe": recipe} if recipe and machine.startswith("assembling") else {}
            self.add(machine, mx, y + 3, **extra)
            for side, slot_y, toward in (("N", y + 2, "south"), ("S", south, "north")):
                used = False
                for k, (lane, item) in enumerate(((side + "1", "inserter"), (side + "2", "long-handed-inserter"))):
                    if lane in lanes:
                        drop = toward if lanes[lane][0] == "in" else OPPOSITE[toward]
                        self.add(item, mx + k, slot_y, drop=drop)
                        used = True
                if used or side == "N":
                    self.add("small-electric-pole", mx + 2, slot_y)
        for lane in lanes:
            self.held.update((x + i, rows[lane]) for i in range(width))
        return Row(self, x, width, {lane: (rows[lane], *spec) for lane, spec in lanes.items()})

    # --- output ---------------------------------------------------------------------------

    def bill(self):
        out = {}
        for e in self.entities:
            out[e["item"]] = out.get(e["item"], 0) + 1
        return out

    def save(self):
        if self.problems:
            raise SystemExit(f"{self.name}: cannot lay this out:\n  " + "\n  ".join(self.problems))
        PLANS.mkdir(exist_ok=True)
        path = PLANS / f"{self.name}.json"
        ranked = sorted(range(len(self.entities)), key=lambda i: self.order[i])
        lines = ",\n".join("  " + json.dumps(self.entities[i], ensure_ascii=False) for i in ranked)
        path.write_text('{\n "name": %s,\n "description": %s,\n "entities": [\n%s\n ]\n}\n' % (
            json.dumps(self.name), json.dumps(self.description, ensure_ascii=False), lines), encoding="utf-8")
        return path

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
        return self.world.draw(min(xs) - margin, min(ys) - margin, max(xs) + margin + 1, max(ys) + margin + 1, marks)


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
    Every lane gets a chest filled by an inserter next to where it starts, so builders can
    fetch any bus item, and each band has a line of poles across the bus.
    """
    PITCH, BAND, FAR = 3, 12, 400
    STOCK = 8  # stacks a depot chest takes before its inserter stops

    def __init__(self, plan, x, top, row_east):
        self.p, self.next_x, self.top, self.row_east = plan, x, top, row_east
        self.lanes = {}   # item -> [x, y of the next tile north]
        self.bands = 0
        self.depots = []  # (item, chest tile)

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

    def tap(self, item, line_y, row):
        """Split `item` off its lane and run it west along row line_y through `row`."""
        p = self.p
        x = self.lanes[item][0]
        self.extend(item, line_y + 2)
        p.held.discard((x, line_y + 1))
        p.add("splitter", x - 1, line_y + 1, dir="north")
        self.lanes[item][1] = line_y
        p.held.difference_update((row.x + i, line_y) for i in range(row.width))
        p.route((x - 1, line_y), (row.x, line_y), last="west", straight=True)

    def row(self, recipe, n, inputs, output=None, machine="assembling-machine-1", stock=None):
        """One band: n machines making `recipe` from `inputs` ({"N1": item, ...}), their
        product (if `output` is true) going onto a new lane. `stock` is how many stacks the
        lane's depot chest holds for the builders (0: no depot). Returns the band's top row."""
        p = self.p
        y = self.top - self.BAND * self.bands
        self.bands += 1
        p.phase = self.bands
        lanes = {lane: ("in", item) for lane, item in inputs.items()}
        out_lane = next(l for l in ("S1", "N1", "S2", "N2") if l not in lanes) if output else None
        if output:
            lanes[out_lane] = ("out", output)
        row = p.machine_row(self.row_east - 3 * n + 1, y, n, machine, recipe, lanes)
        for lane, item in inputs.items():
            self.tap(item, row.lanes[lane][0], row)
        if output:
            line = row.lanes[out_lane][0]
            p.held.difference_update((row.x + i, line) for i in range(row.width))
            x = self.next_x
            p.route((row.x, line), (x - 1, line), straight=True)
            self.lane(output, line)
            if stock != 0:
                self.depot(output, y + 5, stock)
        # Poles across the bus on the band's middle row, and one further north to link bands.
        first = min(l[0] for l in self.lanes.values())
        for lx, _ in self.lanes.values():
            p.add("small-electric-pole", lx - 1, y + 4)
        p.add("small-electric-pole", first - 1, y - 2)
        return y
