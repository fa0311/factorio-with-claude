"""The west oil field: pumpjacks on its six wells and a crude pipe to the refinery block.

  bin/oil-west              generate plans/oil-west.json (picture of the field, bill, segment sizes, check)
  bin/oil-west -q           the same without the picture
  bin/oil-west --assume     dry run on ASSUMED ground: the wells from docs/oil.md put into an in-memory
                            copy of the map, everything west of the charted edge taken as open land;
                            prints the numbers, saves nothing
  bin/oil-west ground       is the field known to runtime/world.db yet?

The field (wells at -257..-238, -159..-143, 818 % = 82 crude/s when read on 2026-12-19) lies in
chunks that are generated but not charted, so runtime/world.db knows nothing there until a
scout has walked there (bin/scout go) and the area is scanned. Until then this generator stops
with a message instead of planning on ground it cannot see.

Design (docs/oil-west.md): one pipe from the field to the crude network of the refinery block,
which oil-east already feeds. A pipe network (fluid segment) may span at most 320 tiles
(utility constant default_pipeline_extent), and the field is about 330 tiles west of the header,
so a pump splits it in two: it stands west of the factory (x -105..-65), where both halves stay
under LIMIT tiles across, including oil-east's trunk that shares the second half. Power: a pole
line from the base's nearest pole to the pump, on to the field (pump 29 kW, pumpjacks 6 x 90 kW).
Four gun turrets (20 magazines each) on the south side of the field, toward the nest at (-250,-55).
The router is agent/oil.py's (FluidPlan.connect, pumpjack_field); nothing of oil.py is changed.
"""
import json
import sys

from . import oil
from .layout import PLANS, STEP
from .oil import FluidPlan, PROTOS, fluid_networks, footprint, load, context, connections

NAME = "oil-west"
FIELD = (-262, -164, -232, -137)          # the wells and a margin (tiles, inclusive)
FIELD_CHUNKS = [(-9, -6), (-9, -5), (-8, -6), (-8, -5)]
PUMP_BOX = (-105, -175, -65, -135)        # where the pump may stand (x, y of its west tile)
PUMP_AIM = (-85, -155)
EXTENT = 320                               # default_pipeline_extent (read from the game)
LIMIT = 300                                # what we allow a segment, to leave room for changes
NESTS = [((-249.75, -55.25), 80), ((-104.2, -271.8), 100), ((-311.25, -272.5), 90)]  # centre, keep-out radius
GROWTH = (-64, -260, 44, -138)            # where the factory's future bands and bus lanes go
TURRETS = 4
# Tiles under the labs' rows where late.py (purple-labs) stands a long inserter for every lab: a
# pipe-to-ground end on one of them leaves that lab without purple and yellow packs.
LAB_SPOTS = {(x, y) for x in range(-30, 6) for y in (-129, -117)}
AMMO = ("firearm-magazine", 20)
# The wells as the game listed them on 2026-12-19 (docs/oil.md), for --assume only.
ASSUMED_WELLS = {(-257, -151): 398591, (-253, -159): 401558, (-252, -143): 306885,
                 (-250, -152): 720806, (-249, -145): 393832, (-238, -157): 232388}
# Iron (and copper) per item, through the recipes in runtime/world.db (2.1.25).
RAW = {"pipe": (1, 0), "pipe-to-ground": (7.5, 0), "pump": (15, 0), "pumpjack": (60, 7.5),
       "small-electric-pole": (0, 0.5), "gun-turret": (40, 10)}


def ground_known(world):
    """Chunks of the field that runtime/world.db has nothing about (no entity, ore or water row)."""
    empty = []
    for cx, cy in FIELD_CHUNKS:
        box = (cx * 32, cx * 32 + 32, cy * 32, cy * 32 + 32)
        rows = sum(world.db.execute(f"select count(*) from {t} where x >= ? and x < ? and y >= ? and y < ?",
                                    box).fetchone()[0] for t in ("entity", "resource", "water"))
        if rows == 0:
            empty.append((cx, cy))
    return empty


def require_ground(world):
    empty = ground_known(world)
    found = oil.wells(world, FIELD)
    if empty or not found:
        raise SystemExit(
            "oil-west: the west field is not known yet.\n"
            f"  runtime/world.db has no data in chunks {empty or FIELD_CHUNKS} "
            f"and {len(found)} crude-oil tiles in {FIELD}.\n"
            "  The ground there is not charted. Send a scout first, then generate again:\n"
            "    bin/scout go            (walks there and back, then scans -288 -192 -96 -128)\n"
            "  or, once a radar has charted it: bin/world scan -288 -192 -96 -128\n"
            "  (bin/oil-west --assume shows the design on assumed ground without saving.)")


class WestPlan(FluidPlan):
    """FluidPlan whose pumpjack field takes its power from the pump's pole, not the base's
    nearest built pole (that one is in the south-west, near the nest at (-250,-55))."""
    feed = None

    def nearest_pole(self, x, y, built=True):
        return self.feed or super().nearest_pole(x, y, built)

    def can_ptg(self, t, fluid, facing, avoid=()):
        # Never on a line where another pair passes below, whatever its axis (bin/oil check
        # takes the first pipe-to-ground on the line as the partner).
        return not self.dive.get(t) and super().can_ptg(t, fluid, facing, avoid)

    def _under_clear(self, a, b, axis):
        # Not under a pipe-to-ground of either axis: bin/oil check (and maybe the game) takes
        # the first one on the line as the partner. This kept the trunk off the water riser of
        # oil-advanced at (60,-129), which the pair (52,-129)-(62,-129) used to pass under.
        dx, dy = (b[0] > a[0]) - (b[0] < a[0]), (b[1] > a[1]) - (b[1] < a[1])
        t = (a[0] + dx, a[1] + dy)
        while t != b:
            if self.pipe.get(t, ("", ""))[1] == "pipe-to-ground":
                return False
            t = (t[0] + dx, t[1] + dy)
        return super()._under_clear(a, b, axis)

    def _foreign(self):
        """Also keep off the pipes of later versions of other plans (oil-advanced: its water
        header runs under the crude header), which FluidPlan leaves out of its context while
        the plans they replace exist."""
        super()._foreign()
        later = [q.stem for q in PLANS.glob("*.json")
                 if q.stem != NAME and json.loads(q.read_text(encoding="utf-8")).get("replaces")]
        ents = [e for _, e in load(later)]
        nets, _ = fluid_networks(ents)
        fluid_of = {}
        for net in nets:
            fs = [f for f in net["fluids"] if f]
            for n, _ in net["members"]:
                fluid_of[n] = fs[0] if len(fs) == 1 else "?"
        for n, e in enumerate(ents):
            fl = oil.box_fluids(e)
            for box, tile, d, kind, _ in connections(e):
                if kind != "normal":
                    continue
                if e["item"] in oil.PIPES:
                    self.pipe.setdefault(tile, (fluid_of.get(n, "?"), e["item"], e.get("dir", "north")))
                else:
                    dx, dy = STEP[d]
                    self.port.setdefault((tile[0] + dx, tile[1] + dy), (fl.get(box) or "?", oil.OPPOSITE[d]))
        # The lines along which other plans' pipes-to-ground pass below (FluidPlan marks only
        # its own): no pipe-to-ground of ours may stand on them.
        for e in [e for _, e in load(oil.context({self.name}))] + ents:
            if e["item"] != "pipe-to-ground":
                continue
            for _, tile, d, kind, reach in connections(e):
                if kind != "underground":
                    continue
                dx, dy = STEP[d]
                line = [(tile[0] + dx * k, tile[1] + dy * k) for k in range(1, (reach or 10) + 1)]
                end = next((i for i, t in enumerate(line) if self.pipe.get(t, ("", ""))[1] == "pipe-to-ground"
                            or self.world.solid.get(t) == "pipe-to-ground"), None)
                if end is not None:
                    for t in line[:end]:
                        self.dive[t].add("y" if d in ("north", "south") else "x")


def penalty(t):
    """Extra cost for a pipe tile near a nest, and in the ground the factory grows into (the rows
    west of the bus add 12-tile bands northwards from y = -137; a pipe-to-ground pair every 11
    tiles there would be in their way). Through the built factory the pipe dives under the rows."""
    cost = sum(2.0 for (nx, ny), r in NESTS if (t[0] - nx) ** 2 + (t[1] - ny) ** 2 < r * r)
    x1, y1, x2, y2 = GROWTH
    return cost + (1.0 if x1 <= t[0] <= x2 and y1 <= t[1] <= y2 else 0)


def pump_site(p):
    """The west tile of an east-facing pump: both its tiles and the tiles in front of its ports
    free (and no tree), nearest PUMP_AIM; and a free tile beside it for its pole."""
    best = None
    for x in range(PUMP_BOX[0], PUMP_BOX[2] + 1):
        for y in range(PUMP_BOX[1], PUMP_BOX[3] + 1):
            row = [(x + i, y) for i in range(-1, 3)]
            if not all(p.can_pipe(t, "crude-oil") and t not in p.world.wild for t in row):
                continue
            pole = next(((x + i, y + dy) for dy in (-1, 1) for i in (0, 1) if p._can(x + i, y + dy)), None)
            if not pole:
                continue
            d = abs(x - PUMP_AIM[0]) + 2 * abs(y - PUMP_AIM[1])
            if best is None or d < best[0]:
                best = (d, (x, y), pole)
    if not best:
        p.problems.append(f"no room for the pump in {PUMP_BOX}")
        return None, None
    return best[1], best[2]


def segments(names_mine, extra_ents=()):
    """Fluid segments (pipes, pipes-to-ground and tanks joined; pumps and machines end them) that
    contain this plan's pipes, with every plan as context: [(width, height, box, tiles)]."""
    mine = [e for _, e in load(names_mine)] + list(extra_ents)
    others = [e for _, e in load(context({NAME, *names_mine}))]
    ents = [e for e in mine + others if PROTOS.entity(e["item"]) and PROTOS.entity(e["item"])["type"]
            in ("pipe", "pipe-to-ground", "storage-tank")]
    n_mine = sum(1 for e in mine if e in ents)
    nets, _ = fluid_networks(ents)
    out = []
    for net in nets:
        members = {n for n, _ in net["members"]}
        if not any(n < n_mine for n in members):
            continue
        tiles = [t for n in members for t in footprint(ents[n])]
        xs, ys = [t[0] for t in tiles], [t[1] for t in tiles]
        box = (min(xs), min(ys), max(xs), max(ys))
        out.append((box[2] - box[0] + 1, box[3] - box[1] + 1, box, len(members)))
    return out


def turrets(p, jack_tiles):
    """TURRETS gun turrets in a row on the south side of the field, facing the nest at (-250,-55)."""
    cx = round(sum(t[0] for t in jack_tiles) / len(jack_tiles))
    south = max(t[1] for t in jack_tiles) + 3
    for y in range(south, south + 8):
        for x0 in sorted(range(cx - 12, cx + 4), key=lambda x: abs(x + TURRETS - cx)):
            cells = [(x0 + i, y + j) for i in range(2 * TURRETS) for j in (0, 1)]
            if all(p._can(*c) for c in cells):
                for k in range(TURRETS):
                    p.add("gun-turret", x0 + 2 * k, y, put={AMMO[0]: AMMO[1]})
                return (x0, y)
    p.problems.append("no room for the turret row south of the field")


def oil_west(world=None):
    """West oil field: pumpjacks on its 6 wells, a crude pipe with one pump to the refinery block's crude network, poles, 4 turrets."""
    from .world import World
    world = world or World()
    p = WestPlan(NAME, oil_west.__doc__, world=world)
    # Where the pipe ends: the crude header under the refineries, or the pipes of oil-east near it.
    refs = oil.REFINERIES + oil.REFINERIES_LATER
    goals = p.network_goals("crude-oil", foreign=True, box=(refs[0], oil.CRUDE_ROW, max(refs) + 3, oil.CRUDE_ROW))
    if not goals:
        goals = p.network_goals("crude-oil", foreign=True, box=(refs[0] - 4, oil.CRUDE_ROW - 2, 100, oil.CRUDE_ROW + 30))
    # The pump and its pole (phase 0, with the pole line from the base).
    p.phase = 0
    site, pole = pump_site(p)
    if not site:
        return p
    pump = p.machine("pump", site[0], site[1], dir="east", fluid="crude-oil")
    ports = {into: tile for tile, into, _ in p.ports(pump)}
    inlet, outlet = ports["east"], ports["west"]   # into = direction from the port tile into the pump
    p.add("small-electric-pole", *pole)
    p.wire(p.nearest_pole(*pole), pole)
    p.feed = pole
    # The field, its poles chained from the pump's pole, its pipe to the pump (phases 1, 2).
    n, total = oil.pumpjack_field(p, FIELD, {inlet: "east"}, phase_power=1, phase_pipes=2, penalty=penalty)
    # From the pump to the refinery block (phase 3).
    p.phase = 3
    p.connect((outlet, "west"), goals, "crude-oil", margin=40, penalty=penalty, avoid=LAB_SPOTS)
    # Turrets (phase 4).
    p.phase = 4
    jacks = [footprint(e)[4] for e in p.entities if e["item"] == "pumpjack"]
    if jacks:
        turrets(p, jacks)
    p.description += f" ({n} pumpjacks, {total}% = {total / 10:.1f} crude/s when planned; pump at {site})"
    p.pump_site, p.wells = site, (n, total)
    return p


def summary(p):
    bill = p.bill()
    iron = sum(RAW.get(k, (0, 0))[0] * v for k, v in bill.items())
    copper = sum(RAW.get(k, (0, 0))[1] * v for k, v in bill.items())
    pipes = [e for e in p.entities if e["item"] in ("pipe", "pipe-to-ground")]
    xs = [e["x"] for e in pipes]
    lines = [f"bill: {bill}",
             f"raw: iron {iron:.0f}, copper {copper:.0f}, wood {bill.get('small-electric-pole', 0) / 2:.0f}"
             f" (pipes and pipes-to-ground alone: iron {sum(RAW[e['item']][0] for e in pipes):.0f})",
             f"pipe runs from x {min(xs):.0f} to {max(xs):.0f}; {len(pipes)} pipe entities",
             f"power: pump 29 kW + {bill.get('pumpjack', 0)} pumpjacks x 90 kW = "
             f"{29 + 90 * bill.get('pumpjack', 0)} kW"]
    return "\n".join(lines)


def check_segments(p):
    """Segment sizes against the pipeline extent; problems as strings."""
    tmp = oil.RUNTIME / f"{NAME}.seg.json"
    tmp.write_text(json.dumps({"name": NAME + "-tmp", "entities": p.entities}), encoding="utf-8")
    try:
        segs = segments([str(tmp)])
    finally:
        tmp.unlink()
    out, problems = [], []
    for w, h, box, members in segs:
        out.append(f"segment {w} x {h} tiles, box {box}, {members} pipes")
        if max(w, h) > LIMIT:
            problems.append(f"fluid segment {w} x {h} over {LIMIT} (game limit {EXTENT}): {box}")
    return out, problems


def picture(p):
    """The field and the pump (the whole plan is 340 tiles wide): J pumpjack, o crude pipe,
    | - pipe-to-ground, p pump, + pole, G turret, % other plans."""
    glyph = {"pumpjack": "J", "pipe": "o", "pump": "p", "small-electric-pole": "+", "gun-turret": "G"}
    marks = {}
    for t, i in p.tiles.items():
        e = p.entities[i]
        marks[t] = ("|" if e["dir"] in ("north", "south") else "-") if e["item"] == "pipe-to-ground" \
            else glyph.get(e["item"], "?")
    for t in p.reserved:
        marks.setdefault(t, "%")
    x1, y1, x2, y2 = FIELD
    out = [p.world.draw(x1 - 2, y1 - 2, x2 + 3, y2 + 6, marks)]
    if getattr(p, "pump_site", None):
        x, y = p.pump_site
        out.append(p.world.draw(x - 12, y - 6, x + 13, y + 30, marks))
    return "\n".join(out)


def main():
    args = sys.argv[1:]
    if args and args[0] == "ground":
        from .world import World
        w = World()
        empty = ground_known(w)
        print(f"chunks without data: {empty or 'none'}; crude-oil tiles in {FIELD}: {len(oil.wells(w, FIELD))}")
        return
    assume = "--assume" in args
    from .world import World
    world = World()
    if assume:
        print("*** ASSUMED GROUND: wells from docs/oil.md, unknown land taken as open. Nothing is saved. ***")
        for t, amount in ASSUMED_WELLS.items():
            world.ore[t] = ("crude-oil", amount)
    else:
        require_ground(world)
    p = oil_west(world)
    if p.problems:
        print(picture(p))
        raise SystemExit(f"{NAME}: cannot lay this out:\n  " + "\n  ".join(p.problems))
    if "-q" not in args:
        print(picture(p))
    print(p.description)
    print(summary(p))
    segs, problems = check_segments(p)
    for s in segs:
        print("  " + s)
    if problems:
        raise SystemExit("\n".join(problems))
    if assume:
        return
    path = p.save()
    print(path, len(p.entities), "entities")
    oil.check([NAME])
