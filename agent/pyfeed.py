"""Feeds of the purple and yellow science cells (agent/science2.py, docs/science-v2.md "供給").

  bin/pyfeed                    the feed plans, what each gives, each cell's balance per gate
  bin/pyfeed gen [NAME] [-q]    generate plans/v2-feed-{p,y}-*.json (all, or one) and check them
  bin/pyfeed check              lanes, nests, bin/oil check of the saved feeds, the balance
  bin/pyfeed splices [--save]   the tap splitters these feeds need in other plans' belts, as
                                `bin/expand splice` commands; --save puts them in (the operator's
                                step: a splice into a built plan makes the director place the
                                splitter). cellfeed's own plans keep theirs when regenerated.

The cells take their solid inputs at north-facing gate belts on their south edge (bin/science2
gates). The feeds here follow agent/cellfeed.py (same rules, same pieces, same checks):

  - a feed is a branch off a belt that already carries the item, through a splitter in that belt
    (its owner places it: `splices`), or a new mine/furnace unit. Overflow first: the branch
    gets what the source's own consumers leave (`priority` to them), so nothing that runs now
    loses anything and idle drills and full furnaces start working.
  - research is bound by the slowest pack. With purple and yellow at 30/min, v2-cell-1a's
    red/green/blue back up and its gates take a third of their plates; its feeds' overflow is
    the purple cell's first copper and iron (v2-feed-p-copper-0, v2-feed-p-iron-0).
  - nothing within cellfeed.NEST_CLEAR of a nest; trunks keep off fed tiles; tiered() by flow.

Nothing here talks to the game: world.db, plans/ and config/ only.
"""
import json
import math
import sys

from . import cellfeed as cf
from .cellfeed import (BELT, FURNACE_RATE, LANE, POLE, SPLIT_ROW, STEEL_RATE, UG, YELLOW_LANE, feed_plan,
                       furnace_block, gate_pair, gates, keep_clear, nests, power, route, route_legs, tiered)
from .layout import PLANS
from .military import COAL_TAP as MILITARY_COAL_TAP

PURPLE, YELLOW = "v2-purple-1", "v2-yellow-1"


def _x(name):
    return json.loads((PLANS / f"{name}.json").read_text(encoding="utf-8")).get("x", {})


# ---------------------------------------------------------------- tap splitters in other plans

# A splitter put into a source plan's belt (expand.splice: top-left tile, facing, priority).
# The output that is not the source's own belt starts the feed (`start`). Overflow first: where
# the source has consumers of its own (a builders' depot, brick furnaces, v2-cell-1a's gates),
# priority goes to them and the feed takes what they leave.
SPLICES = {
    # coal-nw-export's trunk (x = 17, south): even tap to oil2-plastic's coal inlet (64,-118) (oil2-coal)
    "oil2-coal": {"plan": "coal-nw-export", "tl": (16, -113), "dir": "south", "priority": None, "start": (16, -112)},
    # x-patch-01's south ore belt (y = 137, east: its 12 south drills' 360 stone/min on the way to
    # the lane's 6 brick furnaces) between the drills and the furnaces' feeders: even, the free
    # (south) output is the feed's. Each side gets at least half and all the other leaves
    # (mine-stone-1's patch 16, the feed's first source, is mined out)
    "v2-feed-p-stone-1": {"plan": "x-patch-01", "tl": (-298, 137), "dir": "east", "priority": None, "start": (-297, 138)},
    # brick-west's brick belt (y = 132, east, x-patch-01's 300 bricks/min to brick-1's depot): the
    # right (south) output is the feed's, the left goes on to the depot (10,620 bricks, full)
    "v2-feed-p-brick-1": {"plan": "brick-west", "tl": (-130, 132), "dir": "east", "priority": "left", "start": (-129, 133)},
    # v2-feed-copper-1's plates (y = 301, east, 468/min to v2-cell-1a's copper gate b): the right
    # (south) output goes on to the cell, the left (north) is the purple cell's overflow
    "v2-feed-p-copper-0": {"plan": "v2-feed-copper-1", "tl": (80, 300), "dir": "east", "priority": "right", "start": (81, 300)},
    # v2-feed-iron-3's trunk (y = 292, west, the east plant's belt A overflow, 875/min to both iron
    # gates of v2-cell-1a): the left (south) output goes on to the cell, the right (north) is the
    # purple cell's overflow
    # rocket-smelt's two standing copper rows (20 electric furnaces, 750/min) end in dead belts at
    # x = 193 (y 4 and 11, west) until rocket-rows stands: a splitter on each, rocket-rows keeps
    # priority, the free outputs (192,5) and (192,10) start the yellow cell's copper
    "v2-feed-y-copper-1": [{"plan": "rocket-smelt", "tl": (193, 4), "dir": "west", "priority": "right", "start": (192, 5)},
                           {"plan": "rocket-smelt", "tl": (193, 10), "dir": "west", "priority": "left", "start": (192, 10)}],
    # v2-feed-iron-2's plates (y = 319, west, after its steel branch: 315/min into v2-cell-1a's iron
    # gate splitter): the left (south) output goes on to the cell, the right (north) is yellow's overflow
    "v2-feed-y-iron-0": {"plan": "v2-feed-iron-2", "tl": (135, 318), "dir": "west", "priority": "left", "start": (134, 318)},
    # oil-block-1's battery gate (-135,56, west, iron | copper one lane each): small even taps on
    # the yellow trunks that pass it (a dead-end branch only takes what the battery plant uses)
    "v2-feed-y-battery-1": [{"plan": "v2-feed-y-iron-0", "tl": (-122, 58), "dir": "north", "priority": None, "start": (-122, 57)},
                            {"plan": "v2-feed-y-copper-1", "tl": (-136, 46), "dir": "west", "priority": None, "start": (-137, 47)}],
    # coal-nw-export's trunk (the north-west coal home to coal-1, 25 of 53 NW drills output-blocked:
    # it is backed up): even taps on its straight legs, one for each oil block's coal gate. Pinned
    # (found once by _resolve from `near`) to the splitters that stand in coal-nw-export: y-coal-1
    # on the south-running leg at x = -159, free output west; p-coal-1 on the east-running leg at
    # y = -157, free output north (the trunk goes on from the south output)
    "v2-feed-y-coal-1": {"plan": "coal-nw-export", "tl": (-160, -225), "dir": "south", "priority": None, "start": (-160, -224)},
    "v2-feed-p-coal-1": {"plan": "coal-nw-export", "tl": (-61, -158), "dir": "east", "priority": None, "start": (-60, -158)},
    "v2-feed-p-iron-0": {"plan": "v2-feed-iron-3", "tl": (132, 291), "dir": "west", "priority": "left", "start": (131, 291)},
    # military-pack's grenade coal (agent/military.py COAL_TAP): coal-nw-export's trunk at y = -157
    # where it dives under military-coal's belt (x = -47); even: the free (north) output is a
    # dead-end branch that takes only what the grenades use
    "military-coal": MILITARY_COAL_TAP,
    # steel-3's plate belt (x = 268, south, x-chain-01's column's plates to its 36 stone steel
    # furnaces, whose steel backs up on the bus): the free output is v2-feed-p-iron-1's and has
    # priority (`prefer`): purple is what research waits for; steel-3 gets what purple leaves
    # (found once from near (268, 40) and pinned: a spliced splitter with priority is not found again)
    "v2-feed-p-iron-1": {"plan": "steel-3", "tl": (268, 39), "dir": "south", "priority": "left", "prefer": "feed",
                         "start": (269, 40)},
    # mall-feed's trunk (x-copper-01's plates past its depot to the mall's copper gate (153,-37),
    # which takes ~51/min: the belt stands full on both lanes all the way) on its last west-running
    # stretch (y = -24): even, the mall's side is a dead end that backs up at what the mall uses,
    # everything else is the home bus copper lane's (v2-feed-bus-copper-1)
    # (found once from near (160, -24) and pinned: tiles (160,-24) and (160,-23), free output south)
    "v2-feed-bus-copper-1": {"plan": "mall-feed", "tl": (160, -24), "dir": "west", "priority": None, "start": (159, -23)},
}


def _taps(feed):
    s = SPLICES[feed]
    out = s if isinstance(s, list) else [s]
    return [_resolve(t, feed) if t.get("tl") is None else t for t in out]


_RESOLVED = {}


def _pinned(plan, but=None):
    """{tl} of the taps SPLICES gives by tile in `plan`'s belts (other feeds' than `but`)."""
    return {tuple(t["tl"]) for f in SPLICES if f != but
            for t in (SPLICES[f] if isinstance(SPLICES[f], list) else [SPLICES[f]])
            if t["plan"] == plan and t.get("tl") is not None}


def free_output(ents, tl, d):
    """(free output tile, start tile) of a splitter at `tl` facing `d` in a belt of `ents`: the
    output whose next tile holds none of `ents` (the other is the source's own belt going on).
    None when both or neither go on."""
    from .expand import _cells, splitter_tiles
    from .layout import STEP
    dx, dy = STEP[d]
    taken = {c for e in ents for c in _cells(e)}
    outs = [(o, (o[0] + dx, o[1] + dy)) for o in splitter_tiles(tl, d)]
    free = [(o, n) for o, n in outs if n not in taken]
    return free[0] if len(free) == 1 else None


def _resolve(t, feed):
    """A tap given only by `near` (a new feed, before it is pinned in SPLICES): fills tl, dir,
    start. A splitter that already stands in the source plan's belt near that point (and is not
    another tap's) is the tap: resolving again on a spliced plan finds the same splice, never a
    second one. Otherwise the straight stretch nearest the point where a splitter fits
    (expand.splice) with its free output tile and the tile after it free on the ground and in
    every saved plan but the feed's own (so the answer does not change once the feed is saved)."""
    key = (t["plan"], tuple(t["near"]))
    if key in _RESOLVED:
        return {**t, **_RESOLVED[key]}
    from .expand import splice, splitter_tiles
    from .layout import STEP
    ents = json.loads((PLANS / f"{t['plan']}.json").read_text(encoding="utf-8"))["entities"]
    pinned = _pinned(t["plan"], feed)
    for e in sorted((e for e in ents if e["item"].endswith("splitter") and math.dist((e["x"], e["y"]), t["near"]) < 60),
                    key=lambda e: math.dist((e["x"], e["y"]), t["near"])):
        d = e.get("dir", "north")
        tl = (math.floor(e["x"] - 0.5), math.floor(e["y"])) if d in ("north", "south") else \
             (math.floor(e["x"]), math.floor(e["y"] - 0.5))
        fo = free_output(ents, tl, d)
        if tl in pinned or fo is None or e.get("priority"):
            continue
        _RESOLVED[key] = {"tl": tl, "dir": d, "start": fo[1], "priority": _prefer(t, tl, d, fo[0])}
        return {**t, **_RESOLVED[key]}
    p = feed_plan("_pyfeed_probe")
    for c in [c for c, (owner, _) in p.reserved.items() if owner == feed]:
        del p.reserved[c]
    cands = sorted(((math.dist((e["x"], e["y"]), t["near"]), e) for e in ents
                    if e["item"].endswith("transport-belt") and math.dist((e["x"], e["y"]), t["near"]) < 60),
                   key=lambda v: v[0])
    for _, e in cands:
        d = e.get("dir", "north")
        bx, by = math.floor(e["x"]), math.floor(e["y"])
        dx, dy = STEP[d]
        for side in (1, -1):
            other = (bx + side * abs(dy), by + side * abs(dx))
            tl = (min(bx, other[0]), min(by, other[1]))
            if not p._can(*other):
                continue
            _, msgs = splice(ents, tl, d)
            if msgs:
                continue
            left, right = splitter_tiles(tl, d)
            free = left if left == other else right
            start = (free[0] + dx, free[1] + dy)
            nxt = (start[0] + dx, start[1] + dy)
            if p._can(*start) and p._can(*nxt):
                # even (no priority): the oil blocks and the trunk's own consumers share what comes;
                # `prefer: feed` gives the feed's output priority
                _RESOLVED[key] = {"tl": tl, "dir": d, "start": start, "priority": _prefer(t, tl, d, free)}
                return {**t, **_RESOLVED[key]}
    raise SystemExit(f"no place for a tap on {t['plan']} near {t['near']}")


def _prefer(t, tl, d, free):
    """The splitter priority of a resolved tap: None (even), or with `prefer: "feed"` the side of
    its free output (the feed's)."""
    if t.get("prefer") != "feed":
        return None
    from .expand import splitter_tiles
    left, _ = splitter_tiles(tuple(tl), d)
    return "left" if tuple(free) == tuple(left) else "right"


def taps_into(plan):
    """[(tl, dir, priority)] of the tap splitters SPLICES puts into `plan`'s belts."""
    return [(tuple(t["tl"]), t["dir"], t.get("priority")) for f in SPLICES for t in _taps(f) if t["plan"] == plan]


def splice_commands():
    out = []
    for feed in SPLICES:
      for s in _taps(feed):
        x, y = s["tl"]
        out.append(f"bin/expand splice {s['plan']} {x} {y} {s['dir']}" + (f" {s['priority']}" if s.get("priority") else "")
                   + f"   # for {feed}")
    return out


def splice_problems():
    """A splice that cannot go into its source plan's belt as it is saved (expand.splice, dry), a
    tap whose free output is not where its feed starts, and a saved feed that starts elsewhere."""
    from .expand import splice
    bad = []
    for feed in SPLICES:
      for s in _taps(feed):
        ents = json.loads((PLANS / f"{s['plan']}.json").read_text(encoding="utf-8"))["entities"]
        out, msgs = splice(ents, s["tl"], s["dir"], s.get("priority"))
        bad += [f"{feed}: {m}" for m in msgs]
        if not msgs:
            starts = feed_starts(out, s)
            if tuple(s["start"]) not in starts:
                bad.append(f"{feed}: the splitter at {tuple(s['tl'])} in {s['plan']} has its free output leading to "
                           f"{sorted(starts) or 'nowhere'}, the feed starts at {tuple(s['start'])}")
      q = PLANS / f"{feed}.json"
      if feed in FEEDS and q.exists():
        x = json.loads(q.read_text(encoding="utf-8")).get("x", {})
        taps = {tuple(t["start"]) for t in _taps(feed)}
        for st in ([x["start"]] if x.get("start") else []) + [t["start"] for t in x.get("splice") or ()]:
            if tuple(st) not in taps:
                bad.append(f"{feed}: the saved plan starts at {tuple(st)}, its tap's free output leads to "
                           f"{sorted(taps)} (bin/pyfeed gen {feed})")
    return bad


def feed_starts(ents, s):
    """{tile} where a feed off the tap `s` (spliced into `ents`) may start: after the output that
    priority does not favour (the one it favours with `prefer: "feed"`); for an even tap after
    the output the source's belt does not go on from (either one when the source belt ends at
    the splitter)."""
    from .expand import splitter_tiles
    from .layout import STEP
    dx, dy = STEP[s["dir"]]
    left, right = splitter_tiles(tuple(s["tl"]), s["dir"])
    nxt = lambda o: (o[0] + dx, o[1] + dy)
    if s.get("priority"):
        fav = left if s["priority"] == "left" else right
        if s.get("prefer") == "feed":       # the feed's own output is the favoured one
            return {nxt(fav)}
        return {nxt(right if fav == left else left)}
    fo = free_output(ents, tuple(s["tl"]), s["dir"])
    if fo:
        return {fo[1]}
    from .expand import _cells
    taken = {c for e in ents for c in _cells(e)}
    return {nxt(o) for o in (left, right) if nxt(o) not in taken}


def pending_splices():
    """[(feed, tap)] of the taps not yet in their source plan's belts (what `splices --save` adds)."""
    from .expand import splice
    out = []
    for feed in SPLICES:
        for s in _taps(feed):
            ents = json.loads((PLANS / f"{s['plan']}.json").read_text(encoding="utf-8"))["entities"]
            new, msgs = splice(ents, s["tl"], s["dir"], s.get("priority"))
            if not msgs and new is not ents:
                out.append((feed, s))
    return out


# ---------------------------------------------------------------- the feeds

def _feed_plan(name):
    """cellfeed.feed_plan with the tiles of every tap splitter in another plan's belts held: a
    tap not yet spliced into its source plan is not in that plan's reserved ground, and a route
    laid over its second tile (v2-feed-p-stone-1's underground at (-75,15)) would block it."""
    from .expand import splitter_tiles
    p = feed_plan(name)
    for f in SPLICES:
        for t in _taps(f):
            if t["plan"] != name:
                p.held.update(splitter_tiles(tuple(t["tl"]), t["dir"]))
    return p


def _gate(cell, key):
    g = gates(cell)[key]
    return (g[0], g[1]), g[3]


def _single(name, cell, key, item, rate, via=(), src="", note="", gate=None, inlet=None, tail=()):
    """A branch from the tap's free output into one gate of `cell` (the gate's own column, from
    the south), legs through `via` [(tile, dir)...]. `gate` (x, y, need): a gate that is not one of
    a science cell's (an oil block's coal gate, a north-facing belt). `inlet` ((x, y), dir): where
    the route ends when the tile below the gate is taken; `tail` [(item, x, y, dir, ug)...]: the
    pieces from there into the gate."""
    ns = nests()
    p = _feed_plan(name)
    if gate:
        gx, gy, need = gate
    else:
        (gx, gy), need = _gate(cell, key)
        keep_clear(p, cell, [(gx, y) for y in range(gy + 1, gy + SPLIT_ROW + 3)])
    end = inlet or ((gx, gy + 1), "north")
    start = _taps(name)[0]["start"]
    for item_, x, y, d, ug in tail:      # first, so the route keeps off them
        p.add(item_, x, y, dir=d, **({"ug": ug} if ug else {}))
    legs_via(p, start, via, end, ns)
    tiered(p, lane=rate, swing=0)          # a branch off a side-load: one lane carries it all
    info = {"kind": "feed", "cell": cell, "item": item, "gates": [key], "from": _taps(name)[0]["plan"],
            "gives": {item: rate}, "start": list(start), "splice": [{k: (list(v) if isinstance(v, tuple) else v)
                                                                    for k, v in t.items()} for t in _taps(name)],
            "need": need}
    p.description = (f"{item} for {cell}: {src} from {start} into the {key} gate ({gx},{gy}): {rate:g}/min "
                     f"(the gate takes {need:g} at the cell's design rate). {note}agent/pyfeed.py")
    return p, info


# x-patch-01's south band: 12 drills (360 stone/min) on one belt to 6 steel furnaces (they take
# up to 450). The even tap passes the feed half of it whatever the furnaces take, and all they
# leave: the whole 360 while the bricks back up (brick-1's depot full, 2026-12-21)
STONE_1_LANE = 12 * 30
STONE_1_RATE = STONE_1_LANE / 2
# where the branch joins the trunk that stands from the feed's first source (column x = -75,
# south to y = 252 and east into the gate): from the west, south of brick-west's belts (y 132, 134)
STONE_1_JOIN = (-75, 146)
# x-patch-01: 20 drills on stone patch 10, 10 steel furnaces, 300 bricks/min on brick-west's belt;
# brick-1's depot is full (10,620), the furnaces stand output-blocked
BRICK_1_RATE = 300


def feed_p_stone_1():
    """Stone: x-patch-01's south ore belt (stone patch 10) east along y ~ 143..146 onto the
    standing trunk column x = -75, south round the cell's west side into the purple stone gate."""
    jx, jy = STONE_1_JOIN
    p, info = _single("v2-feed-p-stone-1", PURPLE, "stone", "stone", STONE_1_LANE,
                      via=[((-296, 143), "east"), ((-140, 146), "east"), ((jx - 1, jy), "east"), ((jx, 230), "south")])
    info["gives"] = {"stone": STONE_1_RATE}
    gx, gy = _gate(PURPLE, "stone")[0]
    p.description = (f"stone for {PURPLE}: x-patch-01's south ore belt (stone patch 10; an even splitter at (-298,137..138) "
                     f"before its 6 brick furnaces) from {tuple(info['start'])} east onto the trunk column at ({jx},{jy}) and "
                     f"into the stone gate ({gx},{gy}): at least {STONE_1_RATE:g}/min, up to {STONE_1_LANE:g} while the "
                     f"furnaces stand full (the gate takes {info['need']:g} at the cell's design rate; the patch's 20 drills "
                     f"give 600 for stone and bricks together). agent/pyfeed.py")
    return p, info


def feed_p_brick_1():
    """Bricks: brick-west's belt (x-patch-01's 300/min, brick-1's depot full) south-east into the
    purple brick gate."""
    return _single("v2-feed-p-brick-1", PURPLE, "stone-brick", "stone-brick", BRICK_1_RATE,
                   via=[((-100, 200), "south"), ((-80, 242), "east")],
                   src="x-patch-01's bricks on brick-west's belt (splitter at (-130,132..133), brick-1's depot keeps priority)")


def _pair(name, cell, item, rate, via=(), src="", note="", lane=None):
    """A branch from SPLICES[name]["start"] into both gates (a, b) of `item` through a fast
    splitter (cellfeed.gate_pair): each gate gets what the other leaves."""
    ns = nests()
    p = _feed_plan(name)
    (ga, gy), na = _gate(cell, f"{item}@a")
    (gb, _), nb = _gate(cell, f"{item}@b")
    inlet = gate_pair(p, (ga, gy), (gb, gy), gy + SPLIT_ROW)
    keep_clear(p, cell, [inlet, (inlet[0], inlet[1] + 1)])
    start = _taps(name)[0]["start"]
    legs_via(p, start, via, (inlet, "north"), ns)
    tiered(p, lane=lane if lane is not None else rate / 2, swing=0)
    info = {"kind": "feed", "cell": cell, "item": item, "gates": [f"{item}@a", f"{item}@b"], "from": _taps(name)[0]["plan"],
            "gives": {item: rate}, "start": list(start), "need": na + nb,
            "splice": [{k: (list(v) if isinstance(v, tuple) else v) for k, v in t.items()} for t in _taps(name)]}
    p.description = (f"{item} for {cell}: {src} from {start} to a splitter into the gates a ({ga},{gy}) and b ({gb},{gy}): "
                     f"up to {rate:g}/min (the gates take {na + nb:g} at the cell's design rate). {note}agent/pyfeed.py")
    return p, info


# v2-cell-1a's feeds: what they give at its design rate (90/min); with research bound by purple
# and yellow (30/min first) the cell's gates take about a third and the rest backs up
COPPER_1_RATE = 468          # v2-feed-copper-1's plates
IRON_3_RATE = 875            # v2-feed-iron-3: the east plant's belt A overflow


def feed_p_copper_0():
    """Copper: v2-feed-copper-1's plates past an overflow splitter (v2-cell-1a keeps priority)
    west into the purple copper gates."""
    return _pair("v2-feed-p-copper-0", PURPLE, "copper-plate", COPPER_1_RATE,
                 via=[((20, 282), "west"), ((-27, 280), "west")],
                 src="v2-feed-copper-1's plates (splitter at (80,300..301), v2-cell-1a's gate b keeps priority)",
                 note="It gets what v2-cell-1a leaves: about two thirds while research is bound by purple and yellow. ")


def even_split(rate, a, b):
    """What the two outputs of an even splitter pass when `rate` comes in and they take at most
    `a` and `b` a minute: half each, and what one side cannot take goes to the other."""
    x, y = min(a, rate / 2), min(b, rate / 2)
    return min(a, rate - y), min(b, rate - x)


def _iron_steel(name, cell, rate, n, area, near, via, src, mixed=None):
    """Iron and steel: a branch (SPLICES[name]["start"], `rate` iron/min at most) through `via`
    to an even splitter beside an electric furnace block of 2n furnaces for steel: one output
    north into the cell's iron gate, the other into the block, whose steel goes into the steel
    gate. A full side sends everything to the other. `mixed`: the key of a gate that takes steel
    on its east lane beside another item on its west lane (yellow's battery|steel-plate): a
    splitter on the steel line sends it a share, side-loaded from the east; the tile south of
    that gate's column stays free for the other item (its line comes up from the south)."""
    ns = nests()
    p = _feed_plan(name)
    (ix, gy), need_i = _gate(cell, "iron-plate")
    (sx, _), need_s = _gate(cell, "steel-plate")
    cols = [ix, sx] + ([_gate(cell, mixed)[0][0]] if mixed else [])
    keep_clear(p, cell, [(c, y) for c in cols for y in range(gy + 1, gy + SPLIT_ROW + 3)]
               + ([(cols[-1] + 1, gy + 3)] if mixed else []))
    site = cf.find_block_site(p, n, area, ns, out="east", near=near)
    if site is None:
        p.problems.append(f"no free ground for the steel block in {area}")
        return p, {}
    blk = furnace_block(p, *site, n, out="east")
    start = _taps(name)[0]["start"]
    # the even splitter (facing west, tiles (ex, ey-1), (ex, ey)) near the block's north-east
    # corner: the free spot with its two outputs and its input free, nearest that corner
    cx, cy = blk["box"][2] + 5, blk["box"][1] - 3
    need = lambda x, y: [(x, y - 1), (x, y), (x - 1, y - 1), (x - 1, y), (x + 1, y), (x + 2, y)]
    spots = sorted(((abs(x - cx) + abs(y - cy), x, y) for x in range(cx - 12, cx + 13) for y in range(cy - 12, cy + 13)))
    ex, ey = next(((x, y) for _, x, y in spots if all(p._can(*t) for t in need(x, y))), (cx, cy))
    legs_via(p, start, via, ((ex + 1, ey), "west"), ns)
    p.add(cf.SPLITTER, ex, ey - 1, dir="west")          # outputs (ex-1, ey-1) north, (ex-1, ey) south
    route(p, (ex - 1, ey - 1), (ix, gy + 1), last="north", ns=ns)
    route(p, (ex - 1, ey), blk["ore_in"], last=blk["ore_dir"], ns=ns)
    if mixed:
        (mx, _), need_m = _gate(cell, mixed)
        col = [(mx, y) for y in range(gy + 1, gy + 4)]           # the mixed gate's column, 3 tiles
        p.belt([col[-1], col[0]], item=BELT, last="north")
        p.held.add((mx, gy + 4))                                  # its other item comes in from the south here
        # the steel line: north-facing splitter SPLIT_ROW + 2 rows south of the steel gate
        # below whatever crosses the gate rows (another feed's trunk), with room to dive under it
        low = max([y for y in range(gy + 1, gy + SPLIT_ROW + 4) if not p._can(sx, y) or not p._can(sx + 1, y)], default=gy)
        sy = max(gy + SPLIT_ROW + 2, low + 3)
        while not all(p._can(sx + i, sy + j) for i in (0, 1) for j in (-1, 0)) or not p._can(sx, sy + 1):
            sy += 1
        p.add(cf.SPLITTER, sx, sy, dir="north")                   # left (sx, sy-1) up to the gate, right (sx+1, sy-1)
        route(p, (sx, sy - 1), (sx, gy + 1), last="north", ns=ns)
        route(p, (sx + 1, sy - 1), (mx + 1, gy + 3), last="west", ns=ns, avoid=[(mx, gy + 4)])
        route(p, blk["plates_out"], (sx, sy + 1), last="north", ns=ns, avoid=[(mx, gy + 4)])
        p.held.discard((mx, gy + 4))
    else:
        route(p, blk["plates_out"], (sx, gy + 1), last="north", ns=ns)
    power(p, blk["pole"])
    # what the branch brings is split evenly; the iron gate takes its share at 30/min, the rest
    # backs up into the steel side: steel = what is left after the gate, up to the block's make
    iron, steel = even_split(rate, need_i * 30 / _x(cell)["spm"],
                             5 * min(2 * n * STEEL_RATE, (need_s + (_gate(cell, mixed)[1] / 3 if mixed else 0)) * 30 / _x(cell)["spm"]))
    steel /= 5
    tiered(p, lane=rate / 2, swing=5 * STEEL_RATE)
    gates_ = ["iron-plate", "steel-plate"] + ([mixed] if mixed else [])
    info = {"kind": "feed", "cell": cell, "item": "iron-plate", "gates": gates_, "from": _taps(name)[0]["plan"],
            "start": list(start), "furnaces": 2 * n, "per_lane": n, "block": list(blk["box"]),
            "gives": {"iron-plate": round(iron, 1), "steel-plate": round(steel, 1)}, "furnace_rate": STEEL_RATE,
            "makes": 2 * n * STEEL_RATE, "need": {"iron-plate": need_i, "steel-plate": need_s},
            "splice": [{k: (list(v) if isinstance(v, tuple) else v) for k, v in t.items()} for t in _taps(name)]}
    p.description = (f"Iron and steel for {cell}: {src}, to an even splitter: one side north into the iron gate ({ix},{gy}), "
                     f"the other into {2 * n} electric furnaces in two rows of {n} at {site} making up to "
                     f"{2 * n * STEEL_RATE:g} steel/min ({10 * n * STEEL_RATE:g} iron) into the steel gate ({sx},{gy})"
                     + (f" and, through a splitter, side-loaded from the east onto the east lane of the {mixed} gate "
                        f"({_gate(cell, mixed)[0][0]},{gy}) (its other item comes up the column from ({_gate(cell, mixed)[0][0]},{gy + 4}))"
                        if mixed else "")
                     + ". A full side sends everything to the other. agent/pyfeed.py")
    return p, info


def feed_p_iron_0():
    """Iron and steel for purple: v2-feed-iron-3's trunk past an overflow splitter (v2-cell-1a keeps priority)."""
    gy = _gate(PURPLE, "iron-plate")[0][1]
    sx = _gate(PURPLE, "steel-plate")[0][0]
    return _iron_steel("v2-feed-p-iron-0", PURPLE, IRON_3_RATE, STEEL_N, (-90, gy + 14, 40, gy + 80), (sx - 20, gy + 30),
                       [((60, 285), "west")],
                       "v2-feed-iron-3's trunk past an overflow splitter at (132,291..292) (v2-cell-1a keeps priority), west")


IRON_2_RATE = 840 - 525      # v2-feed-iron-2's plates after its steel branch (v2-feed-steel-1 takes 525)
Y_STEEL_N = 6                # 12 electric furnaces: 90 steel/min, the yellow cell's 70 + 10 at 30/min
Y_IRON_VIA = [((60, 316), "west"), ((-5, 316), "west"), ((-95, 300), "north"), ((-95, 200), "north"),
              ((-95, 110), "north"), ((-120, 60), "west")]


def feed_y_iron_0():
    """Iron and steel for yellow: v2-feed-iron-2's plates past an overflow splitter (v2-cell-1a
    keeps priority), west and north round the purple cell into the yellow cell's gates."""
    gy = _gate(YELLOW, "iron-plate")[0][1]
    ix = _gate(YELLOW, "iron-plate")[0][0]
    # the free strip west of the standing belt ring (x -253..-167, y 63..89, no plan's) south of the gates
    return _iron_steel("v2-feed-y-iron-0", YELLOW, IRON_2_RATE, Y_STEEL_N, (-292, gy + 10, -250, gy + 70), (-270, gy + 25),
                       Y_IRON_VIA,
                       "v2-feed-iron-2's plates past an overflow splitter at (135,318..319) (v2-cell-1a keeps priority), "
                       "west along y ~316, north on x ~-95 west of the purple cell, west along y ~60",
                       mixed="battery|steel-plate")


def snap(p, t, d, ns, r=10):
    """The free tile nearest `t` from which a belt can go on `d` (it and the next tile free,
    neither fed by anything nor near a nest): a corridor waypoint that the ground decides."""
    box = (t[0] - r - 2, t[1] - r - 2, t[0] + r + 2, t[1] + r + 2)
    bad = cf.fed_tiles(p, box) | cf.nest_tiles(box, ns)
    sx, sy = cf.STEPS[d]
    for k in range(r + 1):
        ring = sorted(((dx, dy) for dx in range(-k, k + 1) for dy in range(-k, k + 1) if max(abs(dx), abs(dy)) == k),
                      key=lambda v: (abs(v[0]) + abs(v[1]), v))
        for dx, dy in ring:
            c, n = (t[0] + dx, t[1] + dy), (t[0] + dx + sx, t[1] + dy + sy)
            if p._can(*c) and p._can(*n) and c not in bad and n not in bad:
                return c
    p.problems.append(f"no free waypoint within {r} of {t}")
    return t


def legs_via(p, start, via, end, ns):
    """route_legs through corridor points snapped to free ground (snap), then into `end` (tile, dir)."""
    route_legs(p, start, [(snap(p, t, d, ns), d) for t, d in via] + [end], ns=ns)


# corridor from the rocket block to the yellow cell's south side (chosen on the free-ground map,
# 2026-12-20): out of rocket-rows' south-west corner, north of the lake (y ~40), west along y ~50
Y_COPPER_VIA = [((150, 29), "west"), ((100, 38), "west"), ((40, 40), "west"), ((-30, 46), "west"), ((-150, 52), "west")]
ROCKET_COPPER = 20 * FURNACE_RATE        # the two standing rows' furnaces


def feed_y_copper_1():
    """Copper: rocket-smelt's two standing copper rows (dead ends until rocket-rows stands, which
    keeps priority) west through the base into the yellow copper gates."""
    ns = nests()
    name, cell = "v2-feed-y-copper-1", YELLOW
    p = _feed_plan(name)
    (ga, gy), na = _gate(cell, "copper-plate@a")
    (gb, _), nb = _gate(cell, "copper-plate@b")
    inlet = gate_pair(p, (ga, gy), (gb, gy), gy + SPLIT_ROW)
    keep_clear(p, cell, [inlet, (inlet[0], inlet[1] + 1)])
    a, b = _taps(name)
    # the pocket between the rows (x 192, y 5..9): row y=4's branch down into the tile row y=11's
    # splitter feeds; it side-loads that tile's north lane, the lane row y=11's plates are on too
    p.belt([a["start"], (192, 9)], item=BELT, last="south")
    legs_via(p, b["start"], Y_COPPER_VIA, (inlet, "north"), ns)
    tiered(p, lane=ROCKET_COPPER, swing=0)            # both rows on one lane: 750 > a yellow lane
    info = {"kind": "feed", "cell": cell, "item": "copper-plate", "gates": ["copper-plate@a", "copper-plate@b"],
            "from": "rocket-smelt", "gives": {"copper-plate": ROCKET_COPPER}, "start": list(b["start"]), "need": na + nb,
            "splice": [{k: (list(v) if isinstance(v, tuple) else v) for k, v in t.items()} for t in (a, b)]}
    p.description = (f"Copper for {cell}: rocket-smelt's two standing copper rows (20 electric furnaces, up to "
                     f"{ROCKET_COPPER:g}/min, dead ends at x = 193 until rocket-rows stands) through splitters at (193,4..5) "
                     f"and (193,10..11) that give rocket-rows priority, west through the base north of the lake into a "
                     f"splitter on the gates a ({ga},{gy}) and b ({gb},{gy}) (they take {na + nb:g} at the cell's design rate). "
                     "agent/pyfeed.py")
    return p, info


# ---------------------------------------------------------------- wave 2: copper patch 66

# Copper patch 66 (600,-63), 6.56 M ore on 1,406 tiles, the nearest copper of 1 M+ that no plan
# mines and no nest reaches (176 tiles to the nearest spawner). North-flowing drill strips
# (cellfeed.drill_strip) ten columns apart (three walkway columns between strips); each strip's
# ore into its own electric furnace block west of the patch, sized to the strip; a plan's two
# blocks merge on a splitter (lane by lane) into one fast trunk to the second input of a cell's
# copper gate pair. Strip column -> (first row, last row): the rows its belt column runs free
# (water north of 613, a gun turret at (603,-40)).
CU66 = {
    "v2-feed-p-copper-1": {"cell": PURPLE, "strips": {583: (-86, -42), 593: (-86, -42)},
                           "area": (470, -135, 579, -40), "near": (560, -90),
                           # round the west side of the cliff arc (x 420..520, y -60..-36, open to the south)
                           "via": [((500, -66), "west"), ((412, -62), "south"), ((410, -30), "south"), ((395, -14), "south"),
                                   ((393, 57), "south"),
                                   ((300, 62), "west"), ((266, 64), "south"), ((266, 300), "south"), ((160, 312), "west"),
                                   ((60, 312), "west"), ((-10, 312), "west")]},
    # one strip: its plates side-load the empty lane of v2-feed-y-copper-1's trunk (rocket-smelt's
    # copper is all on the other lane), which is the only way into the yellow cell's gates north
    # of the lake; one lane carries 900, so one block of 24 furnaces. Strip 613 (13 drills) is left
    # for a second trunk once the ground south of the lake is free.
    "v2-feed-y-copper-2": {"cell": YELLOW, "strips": {603: (-86, -42)},
                           "area": (470, -135, 579, -40), "near": (540, -110), "join": "v2-feed-y-copper-1",
                           "via": [((500, -100), "west"), ((440, -60), "west"), ((360, -45), "west"), ((280, -45), "west"),
                                   ((215, 31), "west")]},
}


def join_tile(p, plan, ns, xmin=100, xmax=190):
    """A tile of `plan`'s trunk to side-load from the south: a west-facing belt with west-facing
    belts on both sides and two free, unfed tiles south of it; the east-most one."""
    ents = json.loads((PLANS / f"{plan}.json").read_text(encoding="utf-8"))["entities"]
    west = {(math.floor(e["x"]), math.floor(e["y"])) for e in ents
            if e["item"].endswith("transport-belt") and e.get("dir") == "west"}
    box = (xmin - 2, min(y for _, y in west) - 3, xmax + 2, max(y for _, y in west) + 3)
    bad = cf.fed_tiles(p, box) | cf.nest_tiles(box, ns)
    for x, y in sorted(west, key=lambda t: -t[0]):
        if xmin <= x <= xmax and (x - 1, y) in west and (x + 1, y) in west and \
                all(p._can(x, y + k) and (x, y + k) not in bad for k in (1, 2)):
            return (x, y)
    return None


def merge(p, a, b, at, d, ns):
    """Two belts into one: a splitter facing `d` with its top-left tile `at`, `a` and `b` routed
    into its two inputs, only its left output used (a splitter with one output passes everything
    there, lane by lane). Returns the left output tile."""
    from .expand import splitter_tiles
    left, right = splitter_tiles(at, d)
    sx, sy = cf.STEPS[d]
    p.add(cf.SPLITTER, *at, dir=d)
    lo, ro = (left[0] + sx, left[1] + sy), (right[0] + sx, right[1] + sy)
    li, ri = (left[0] - sx, left[1] - sy), (right[0] - sx, right[1] - sy)
    p.held |= {ro, lo}
    route(p, a, li, last=d, ns=ns, avoid=[ri])
    route(p, b, ri, last=d, ns=ns)
    p.held.discard(lo)
    return lo


def feed_cu66(name):
    c = CU66[name]
    cell = c["cell"]
    ns = nests()
    p = _feed_plan(name)
    g = cf._game()
    r = g.drill("copper-ore")
    (ga, gy), na = _gate(cell, "copper-plate@a")
    (gb, _), nb = _gate(cell, "copper-plate@b")
    if c.get("join"):
        t = join_tile(p, c["join"], ns)
        if t is None:
            p.problems.append(f"no straight west-facing stretch of {c['join']} with free ground south of it")
            return p, {}
        inlet, last = (t[0], t[1] + 1), "north"     # side-loads the trunk's south (empty) lane
    else:
        inlet, last = (ga + 1, gy + SPLIT_ROW + 1), "north"   # the gate pair's east input (the overflow feed has the west one)
        keep_clear(p, cell, [inlet, (inlet[0], inlet[1] + 1)])
    taken = cf.taken_ore(p)
    blocks, drills, ore = [], 0, 0.0
    for bx, (y1, y2) in c["strips"].items():
        n_d, top, mined = cf.drill_strip(p, "copper-ore", bx, y1, y2, taken)
        taken |= mined
        if not top:
            continue
        rate = n_d * r
        n = max(1, math.ceil(rate / FURNACE_RATE / 2))
        site = cf.find_block_site(p, n, c["area"], ns, out="west", near=c["near"])
        if site is None:
            p.problems.append(f"strip {bx}: no free ground for a block of {2 * n} furnaces in {c['area']}")
            return p, {}
        blk = furnace_block(p, *site, n, out="west")
        route(p, (top[0], top[1] - 1), blk["ore_in"], last=blk["ore_dir"], ns=ns)
        power(p, blk["pole"])
        poles = [t for t, i in p.tiles.items() if p.entities[i]["item"] == POLE and abs(t[0] - bx) <= 1 and t[1] >= top[1]]
        if poles:
            power(p, min(poles, key=lambda t: t[1]))
        blocks.append((blk, n, rate))
        drills += n_d
        ore += rate
    if len(blocks) == 2:
        (b1, n1, _), (b2, n2, _) = blocks
        x0 = min(b1["box"][0], b2["box"][0]) - 4
        y0 = (b1["box"][3] + b2["box"][1]) // 2
        at = snap(p, (x0, y0), "west", ns)
        out = merge(p, b1["plates_out"], b2["plates_out"], at, "west", ns)
    else:
        (b1, n1, _), n2 = blocks[0], 0
        out = b1["plates_out"]
    legs_via(p, out, c["via"], (inlet, last), ns)
    plates = min(ore, 2 * (n1 + n2) * FURNACE_RATE, LANE if c.get("join") else 2 * LANE)
    lane = (n1 + n2) * FURNACE_RATE
    tiered(p, lane=max(lane, max(max(sd.values()) for sd in p.strip_sides) * r), swing=FURNACE_RATE)
    info = {"kind": "feed", "cell": cell, "item": "copper-plate", "gates": ["copper-plate@a", "copper-plate@b"],
            "patch": 66, "drills": drills, "ore_per_min": round(ore), "furnaces": 2 * (n1 + n2), "blocks": [list(b["box"]) for b, _, _ in blocks],
            "gives": {"copper-plate": round(plates)}, "need": na + nb, "join": list(inlet),
            **({"onto": c["join"]} if c.get("join") else {})}
    p.description = (f"Copper for {cell} from copper patch 66 (600,-63): {drills} electric drills in "
                     f"{len(c['strips'])} north-flowing strips (x {', '.join(str(k) for k in c['strips'])}), {round(ore)} ore/min, each "
                     f"strip into its own electric furnace block west of the patch ({2 * n1} + {2 * n2} furnaces), the two "
                     f"blocks' plates merged lane by lane on a splitter into one fast trunk of about "
                     f"{round(abs(out[0] - inlet[0]) + abs(out[1] - inlet[1]))} tiles (Manhattan) "
                     + (f"side-loading the empty south lane of {c['join']}'s trunk at {inlet} (one lane: 900/min at most), "
                        f"on with it into the copper gate pair a ({ga},{gy}) b ({gb},{gy})" if c.get("join") else
                        f"to the east input {inlet} of the copper gate pair a ({ga},{gy}) b ({gb},{gy})")
                     + f": {round(plates)} copper-plate/min. agent/pyfeed.py")
    return p, info


STEEL_N = 17                 # 34 electric furnaces: 255 steel/min, the purple cell's 250 at 30/min


# ---------------------------------------------------------------- wave 3: rail iron into purple

# rail-iron-e (bin/rail line iron-e) unloads 1,512 iron ore/min at its drop belt's end (491,-1),
# facing west, into nothing. x-chain-01's furnace column (x 282..337, y -8..7: 36 steel furnaces,
# coal-fueled from x-coal-01's belt on y -15/-10, 1,350 plates/min of capacity) has had no ore since
# its trunk was cut (2026-12-20): its ore belt starts at (282,-10) facing east and serpentines
# through both rows; its plates leave west on y = -3 past its builders' depot into steel-3 (36
# stone furnaces, 135 steel/min onto the bus, where steel backs up). Both column belts are yellow:
# 900 ore in, 900 plates out. A splitter in steel-3's plate belt (SPLICES, priority to this feed)
# sends the plates on to the free input of v2-feed-p-iron-0's even splitter beside the purple cell
# (its other input is v2-feed-iron-3's overflow): the iron gate side backs up at what the cell
# uses, everything else goes to its 34 starved electric steel furnaces. No new machine: 0 MW here
# (the steel block's 6.1 MW was counted in p-iron-0 and is drawn once it gets iron).
RAIL_E_DROP = (490, -1)          # the tile after rail-iron-e's last ore belt (491.5,-0.5, west)
CHAIN_ORE_IN = (281, -10)        # behind x-chain-01's ore belt head (282.5,-9.5, east)
CHAIN_RATE = 900                 # the column's yellow ore and plate belts (36 x 37.5 = 1,350 behind them)
P_IRON_0_FREE_IN = (-23, 253)    # v2-feed-p-iron-0's even splitter (-23.5,254, west): its north input
P_IRON_1_ORE_VIA = [((440, -13), "west"), ((350, 14), "west"), ((278, 13), "north"), ((278, -10), "east")]
P_IRON_1_VIA = [((262, 120), "south"), ((262, 270), "south"), ((150, 278), "west"),
                ((60, 276), "west"), ((0, 262), "west")]
IRON_PER_PURPLE = (704.2, 541.7 * 5)   # plates a minute into the iron gate, and into steel, at 65/min


def purple_rate(plates, steel_line=2 * YELLOW_LANE):
    """Purple packs a minute that `plates` iron into p-iron-0's even splitter make, once its iron
    gate side has backed up (then everything the gate does not take goes to the steel furnaces):
    bound by the plates, by the steel side's belt and by the block's 34 furnaces."""
    i, s = (v / 65 for v in IRON_PER_PURPLE)
    return min(65, plates / (i + s), min(steel_line, 2 * STEEL_N * STEEL_RATE * 5) / s)


def feed_p_iron_1():
    """Iron for purple from rail-iron-e: its ore into x-chain-01's idle furnace column, the
    column's plates on into v2-feed-p-iron-0's even splitter (iron gate and steel block)."""
    ns = nests()
    name = "v2-feed-p-iron-1"
    p = _feed_plan(name)
    p.held.add(P_IRON_0_FREE_IN)
    # The station's inserters fill one lane of its fast belt (900/min); a yellow lane takes 450, so
    # the column got half its ore (2026-12-21: 4/0 ore a tile all the way, 12 of 36 furnaces lit).
    # A fast splitter on the drop tile halves the stream; the north half comes back in from the
    # side one tile on, onto the empty lane: 900/min on both lanes of the yellow route.
    dx, dy = RAIL_E_DROP
    bal = [(dx, dy - 1), (dx - 1, dy - 1), (dx - 2, dy - 1)]
    for t in [RAIL_E_DROP] + bal:
        p.held.add(t)
    legs_via(p, (dx - 1, dy), P_IRON_1_ORE_VIA, (CHAIN_ORE_IN, "east"), ns)
    for t in [RAIL_E_DROP] + bal:
        p.held.discard(t)
    p.held.discard(P_IRON_0_FREE_IN)
    tap = _taps(name)[0]
    legs_via(p, tap["start"], P_IRON_1_VIA, (P_IRON_0_FREE_IN, "west"), ns)
    tiered(p, lane=CHAIN_RATE / 2, swing=0)
    p.add("fast-splitter", dx, dy - 1, dir="west")          # tiles (dx, dy-1) and (dx, dy): after tiered, it stays fast
    p.add(BELT, dx - 1, dy - 1, dir="west")
    p.add(BELT, dx - 2, dy - 1, dir="south")                # side-loads the route's second tile from the north
    i, s = (v / 65 for v in IRON_PER_PURPLE)
    r = purple_rate(CHAIN_RATE)
    gives = {"iron-plate": round(r * i, 1), "steel-plate": round(r * s / 5, 1)}
    info = {"kind": "feed", "cell": PURPLE, "item": "iron-plate", "gates": ["iron-plate", "steel-plate"],
            "from": "steel-3", "ore_in": list(RAIL_E_DROP), "start": list(tap["start"]),
            "splice": [{k: (list(v) if isinstance(v, tuple) else v) for k, v in tap.items()}],
            "into": {"plan": "v2-feed-p-iron-0", "tile": list(P_IRON_0_FREE_IN)}, "furnaces": 0, "kw_added": 0,
            "ore": 1512, "plates": CHAIN_RATE, "gives": gives, "purple_per_min": round(r, 1),
            "need": {"iron-plate": IRON_PER_PURPLE[0], "steel-plate": IRON_PER_PURPLE[1] / 5}}
    p.description = (f"Iron for {PURPLE} from rail-iron-e: its ore drop {RAIL_E_DROP} (1,512 ore/min) round the south of "
                     f"x-chain-01's idle furnace column into its ore belt at {CHAIN_ORE_IN} (36 coal-fueled steel furnaces, "
                     f"{CHAIN_RATE} ore/min on its yellow belt; the rest backs up at the station), the column's plates through "
                     f"a splitter in steel-3's plate belt at {tuple(tap['tl'])} (this feed first, steel-3 gets the rest) south on x ~262 and west on y ~278 into the free input {P_IRON_0_FREE_IN} of "
                     f"v2-feed-p-iron-0's even splitter: its iron gate side backs up at what the cell takes, the rest goes "
                     f"to the 34 steel furnaces. With these {CHAIN_RATE} plates alone about {r:.0f} purple/min "
                     f"(iron {gives['iron-plate']:g}, steel {gives['steel-plate']:g}). No new machines. agent/pyfeed.py")
    return p, info


# ---------------------------------------------------------------- the oil blocks' solid inputs

def _oil(n):
    return _x(f"oil-block-{n}")


def feed_y_battery_1():
    """Iron and copper for oil-block-1's batteries: even taps on the two yellow trunks beside it,
    iron side-loaded onto the south lane of a short west-facing belt into the gate (-135,56),
    copper side-loaded onto its north lane at the last tile."""
    ns = nests()
    name = "v2-feed-y-battery-1"
    p = _feed_plan(name)
    gx, gy = _oil(1)["inputs"]["iron-plate|copper-plate"]
    rates = _oil(1)["rates"]
    iron, copper = rates["iron/s"] * 60, rates["copper/s"] * 60
    ti, tc = _taps(name)
    t1, t2 = (gx + 1, gy), (gx + 2, gy)                    # the two tiles east of the gate, west-facing
    # iron: the head of the belt (gx+7) is fed only from the south (a side-load: south lane), then
    # under the block's pieces (gx+3..gx+5) to t2, t1
    head = (gx + 7, gy)
    p.add(BELT, *head, dir="west")
    # A belt whose only input comes from the side is a curve, and a curve carries on both lanes:
    # iron filled the copper lane and no battery was made (2026-12-21). The unfed belt behind
    # the head makes the south entry a true side-load.
    p.add(BELT, head[0] + 1, head[1], dir="west")
    p.add(UG, gx + 6, gy, dir="west", ug="input")
    p.add(UG, *t2, dir="west", ug="output")
    p.add(BELT, *t1, dir="west")
    p.held.add((head[0], head[1] + 1))
    route(p, ti["start"], (head[0] + 1, head[1] + 1), last="west", ns=ns, avoid=[(head[0], head[1] + 1)])
    p.held.discard((head[0], head[1] + 1))
    p.add(BELT, head[0], head[1] + 1, dir="north")          # side-loads the head from the south
    # copper: onto t1 from the north (its north lane)
    p.held.add((t1[0], t1[1] - 1))
    route(p, tc["start"], (t1[0], t1[1] - 2), last="south", ns=ns)
    p.held.discard((t1[0], t1[1] - 1))
    p.add(BELT, t1[0], t1[1] - 1, dir="south")
    tiered(p, lane=max(iron, copper), swing=0)
    info = {"kind": "feed", "cell": "oil-block-1", "item": "iron-plate|copper-plate", "gates": ["iron-plate|copper-plate"],
            "from": "v2-feed-y-iron-0, v2-feed-y-copper-1", "gives": {"iron-plate": round(iron, 1), "copper-plate": round(copper, 1)},
            "takes": {"iron-plate": round(iron, 1), "copper-plate": round(copper, 1)}, "gate": [gx, gy],
            "splice": [{k: (list(v) if isinstance(v, tuple) else v) for k, v in t.items()} for t in (ti, tc)]}
    p.description = (f"Iron and copper for oil-block-1's batteries: even taps on v2-feed-y-iron-0 at {ti['tl']} and "
                     f"v2-feed-y-copper-1 at {tc['tl']} (a dead-end branch takes only what the battery plant uses), into "
                     f"the west-facing gate ({gx},{gy}): iron {iron:g}/min side-loaded onto the south lane at {head}, under the "
                     f"block's pieces, copper {copper:g}/min side-loaded onto the north lane at {t1}. agent/pyfeed.py")
    return p, info


Y_COAL_VIA = [((-120, -150), "south"), ((-112, -60), "south"), ((-113, 20), "south"), ((-185, 92), "west"),
              ((-188, 88), "north")]
P_COAL_VIA = [((-60, -120), "south"), ((-100, -60), "south"), ((-103, 30), "south"), ((-103, 120), "south"),
              ((-103, 300), "south"), ((-40, 330), "east")]


def feed_y_coal_1():
    """Coal for oil-block-1's plastic: coal-nw-export's trunk (backed up) to its coal gate."""
    gx, gy = _oil(1)["coal_gate"]
    need = _oil(1)["rates"]["coal/s"] * 60
    return _single("v2-feed-y-coal-1", "oil-block-1", "coal", "coal", round(need, 1), via=Y_COAL_VIA,
                   src="coal-nw-export's north-west coal (an even tap on its trunk; it stands backed up)", gate=(gx, gy, need))


def feed_p_coal_1():
    """Coal for oil-block-2's plastic: coal-nw-export's trunk (backed up) to its coal gate, round
    the west and south of the purple cell."""
    gx, gy = _oil(2)["coal_gate"]
    need = _oil(2)["rates"]["coal/s"] * 60
    # v2-feed-p-copper-1's trunk runs along the row below the gate: the coal comes up the second
    # column west under it and side-loads the gate belt from the west
    tail = [(UG, gx - 2, gy + 2, "north", "input"), (UG, gx - 2, gy, "north", "output"),
            (BELT, gx - 2, gy - 1, "east", None), (BELT, gx - 1, gy - 1, "south", None),
            (BELT, gx - 1, gy, "east", None)]
    return _single("v2-feed-p-coal-1", "oil-block-2", "coal", "coal", round(need, 1), via=P_COAL_VIA,
                   src="coal-nw-export's north-west coal (an even tap on its trunk; it stands backed up)", gate=(gx, gy, need),
                   inlet=((gx - 2, gy + 3), "north"), tail=tail)


# ---------------------------------------------------------------- the home bus

# The home copper patch is mined out (2026-12-21: 56 of the 66 drills of copper-1 and
# mine-copper-2 `no_minable_resources`, 40 of 42 furnaces `no_ingredients`), and the bus copper
# lane (x = 11, north from (11,-24)) is empty along its whole length. The lane's head is the west
# end of the home furnaces' plate belt (copper-1's, lengthened east by mine-copper-2): y = -24,
# west from (52,-24) to (12,-24) between the furnace rows, then north. Its first tile (52,-24) has nothing behind it (the coal column x = 53 runs south
# past it), so a belt coming up into it from (52,-23) makes it a curve, and a curve keeps both
# lanes: the old belt carries the feed to the lane, and the few furnaces that still get ore drop
# onto the same belt. The source is x-copper-01 (48 stone furnaces, 900/min, patch 78: 2.26 M ore):
# 43 of 48 stood `full_output`, its plates backed up on both lanes of mall-feed's trunk as far as
# (160,-24). West along the free rows between x-east-trunk (y -28..-26) and the row at y = -22,
# under the coal column, round a pole into the head.
BUS_COPPER_HEAD = (52, -24)          # the plate belt's first tile (52.5,-23.5, west; mine-copper-2's piece)
BUS_COPPER_RATE = 2 * YELLOW_LANE    # mall-feed's trunk and the bus lane are yellow belts
MALL_COPPER_USE = 51                 # what the mall takes at its gate (config/plan-graph.json mall-2)
BUS_COPPER_VIA = []


def bus_copper_tail(head=BUS_COPPER_HEAD):
    """[(item, x, y, dir, ug)] from the route's end (hx+3, hy+1) into the head of the plate belt:
    under the coal column (hx+1) and the two tiles west of it, back east along the next row
    (the tile south of the head's neighbour is a pole) and up into the head from the south, so
    that the head's only input is this belt (a curve: both lanes go on)."""
    hx, hy = head
    return [(UG, hx + 2, hy + 1, "west", "input"), (UG, hx - 2, hy + 1, "west", "output"),
            (BELT, hx - 3, hy + 1, "south", None), (BELT, hx - 3, hy + 2, "east", None),
            (BELT, hx - 2, hy + 2, "east", None), (BELT, hx - 1, hy + 2, "north", None),
            (BELT, hx - 1, hy + 1, "east", None), (BELT, hx, hy + 1, "north", None)]


def bus_copper_rate(source=900, other=0, mall=MALL_COPPER_USE):
    """Plates a minute the bus lane gets: mall-feed's branch off x-copper-01's belt is one side of
    an even splitter (the other is v2-feed-copper-0's, taking `other`), the mall's side of this
    feed's even tap takes `mall`; never more than a yellow belt."""
    branch, _ = even_split(source, BUS_COPPER_RATE, other)
    return min(BUS_COPPER_RATE, even_split(branch, BUS_COPPER_RATE, mall)[0])


def feed_bus_copper_1():
    """Copper for the home bus: mall-feed's backed-up trunk (x-copper-01's plates) through an even
    tap west to the head of the home copper furnaces' plate belt, which runs on into the bus copper lane."""
    ns = nests()
    name = "v2-feed-bus-copper-1"
    p = _feed_plan(name)
    hx, hy = BUS_COPPER_HEAD
    tail = bus_copper_tail()
    for item_, x, y, d, ug in tail:      # first, so the route keeps off them
        p.add(item_, x, y, dir=d, **({"ug": ug} if ug else {}))
    tap = _taps(name)[0]
    legs_via(p, tap["start"], BUS_COPPER_VIA, ((hx + 3, hy + 1), "west"), ns)
    tiered(p, lane=YELLOW_LANE, swing=0)
    low, high = bus_copper_rate(other=BUS_COPPER_RATE), bus_copper_rate()
    info = {"kind": "feed", "cell": "home-bus", "item": "copper-plate", "gates": [], "from": "mall-feed",
            "source": "x-copper-01", "gives": {"copper-plate": low}, "up_to": high, "start": list(tap["start"]),
            "head": [hx, hy], "lane": [11, -24], "furnaces": 0, "kw_added": 0,
            "splice": [{k: (list(v) if isinstance(v, tuple) else v) for k, v in tap.items()}]}
    p.description = (f"Copper for the home bus (its patch is mined out, the copper lane x = 11 stood empty): x-copper-01's "
                     f"plates, backed up on mall-feed's trunk, through an even splitter at {tuple(tap['tl'])} (the mall's side "
                     f"is a dead end taking ~{MALL_COPPER_USE}/min) from {tuple(tap['start'])} west under the coal column x = "
                     f"{hx + 1} and up into the head {BUS_COPPER_HEAD} of the home copper furnaces' plate belt (its only input: a curve, both "
                     f"lanes), which runs west between the old furnace rows into the lane at (11,-24): at least {low:g}/min "
                     f"(v2-cell-1a taking its full half of x-copper-01's 900), up to {high:g} while the cell's side stands "
                     f"backed up; a yellow belt carries {BUS_COPPER_RATE}. No new machines. agent/pyfeed.py")
    return p, info


# Generation order: the long trunks first (they need the straightest approach to their gates),
# then the overflow branches and the steel blocks, which route round them. A feed that joins
# another (v2-feed-y-copper-2 onto v2-feed-y-copper-1) comes after it.
FEEDS = {"v2-feed-p-copper-1": lambda: feed_cu66("v2-feed-p-copper-1"),
         "v2-feed-p-copper-0": feed_p_copper_0, "v2-feed-p-iron-0": feed_p_iron_0,
         "v2-feed-p-stone-1": feed_p_stone_1, "v2-feed-p-brick-1": feed_p_brick_1,
         "v2-feed-y-copper-1": feed_y_copper_1, "v2-feed-y-copper-2": lambda: feed_cu66("v2-feed-y-copper-2"),
         "v2-feed-y-iron-0": feed_y_iron_0, "v2-feed-y-battery-1": feed_y_battery_1,
         "v2-feed-y-coal-1": feed_y_coal_1, "v2-feed-p-coal-1": feed_p_coal_1,
         "v2-feed-p-iron-1": feed_p_iron_1, "v2-feed-bus-copper-1": feed_bus_copper_1}


# ---------------------------------------------------------------- balance and checks

def saved():
    return sorted(q.stem for q in PLANS.glob("v2-feed-*.json") if q.stem in FEEDS)


def balance(cell):
    """{item: {"need", "gives", "short"}} of `cell`'s gates against the saved feeds."""
    feeds = [_x(n) for n in saved()]
    return cf.balance(cell, feeds)


def check(names=None):
    names = names or saved()
    problems = cf.check(names) if names else []
    for line in splice_problems():
        print("  " + line)
        problems.append(line)
    return problems


def generate(names=None, quiet=False):
    from .expand import cost
    out = []
    for name in names or list(FEEDS):
        p, info = FEEDS[name]()
        if p.problems:
            raise SystemExit(f"{name}: cannot lay this out:\n  " + "\n  ".join(p.problems))
        info.update(cost(cf._game(), p))
        info["tiering"] = getattr(p, "tiering", None)
        # a later feed's tap in this plan's belts (v2-feed-y-battery-1 on y-iron-0 and y-copper-1)
        from .expand import splice
        for tl, d, prio in taps_into(name):
            p.entities, msgs = splice(p.entities, tl, d, prio, tiles=p.tiles)
            if msgs:
                raise SystemExit(f"{name}: the tap at {tl} for a later feed no longer fits: " + "; ".join(msgs))
        if not quiet:
            print(p.draw())
        p.save(x=info)
        print(f"{name}: {len(p.entities)} entities, {info.get('gives')}, iron {info['iron']}, copper {info['copper']}, kW {info['kw']}")
        out.append(name)
    return out


def print_balance():
    for cell in (PURPLE, YELLOW):
        print(f"\n{cell}: gates against what the feeds give, a minute")
        for item, o in sorted(balance(cell).items()):
            mark = f"  SHORT {o['short']:g}" if o["short"] > 1e-6 else "  ok"
            print(f"  {item:14} need {o['need']:7g}  gives {o['gives']:7g}{mark}")


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print(__doc__)
        for n, c, gives in cf.budget(saved()) if saved() else []:
            print(f"  {n:20} {c['entities']:5} entities  iron {c['iron']:6}  copper {c['copper']:5}  {c['kw']:6} kW  gives {gives}")
        print_balance()
        return
    if args[0] == "gen":
        names = [a for a in args[1:] if not a.startswith("-")] or None
        done = generate(names, quiet="-q" in args)
        sys.exit(1 if check(done) else 0)
    if args[0] == "check":
        bad = check()
        print_balance()
        sys.exit(1 if bad else 0)
    if args[0] == "splices":
        bad = splice_problems()
        for line in bad:
            print("  PROBLEM " + line)
        todo = pending_splices()
        if "--save" in args and not bad:
            from .expand import tap_plan
            for feed, t in todo:
                tap_plan(t["plan"], t["tl"], t["dir"], t.get("priority"))
            return
        for line in splice_commands():
            print(line)
        print(f"{len(todo)} to add: " + (", ".join(f"{f} into {t['plan']} at {tuple(t['tl'])}" for f, t in todo) or "none"))
        sys.exit(1 if bad else 0)
    raise SystemExit(__doc__)
