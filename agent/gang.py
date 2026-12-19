"""The human wave: settlers who mine by hand, smelt in their own stone furnaces and fill local depots.

Workers cost no iron and can be added without limit; the server's UPS is the only limit. A gang
is up to five settlers who stand ON free ore tiles (not under a drill, not on a planned spot),
around a bank of stone furnaces and two chests that every one of them reaches without walking:

  mine K ore -> feed the bank -> collect the plates -> store them in the gang's chest -> again

The founder of a gang is spawned on a stone patch, mines the stone for the furnaces, crafts them,
walks to the gang once and places them. One of the gang crafts the iron chest from its first eight
plates. A coal carrier for every two gangs mines coal by hand and tops the furnaces up. The chests
are written into config/depots.json, so the director's builders pay from them.

  bin/gang plan [N] [--ore KIND] [--patch ID,ID]   where N settlers would stand, and the numbers
  bin/gang start N [--ore iron|copper|stone|coal] [--patch ID,ID] [--step-to M] [--guards R]
                                 raise that kind to N settlers (a detached supervisor grows in
                                 steps 5, 20, 50, 100, 200 ... while the server keeps 57 UPS;
                                 --guards R: one armed guard per R settlers at sites more than
                                 150 tiles from a gun turret, default 10, 0 for none)
  bin/gang feed PLAN [N]         settlers who mine ore and coal into the feeder chests of a smelt
                                 array (the plan's "feeders": [{item, chest, stand}]); no hand smelting
  bin/gang status                settlers, plates per minute, ore left, errors, server health
  bin/gang ups [SECONDS]         measure UPS (game ticks over wall-clock time) and the RCON round trip
  bin/gang stop                  everyone hands in and leaves; the banks and chests stay

State: runtime/gang.json. Log: runtime/logs/gang.log. Plans: plans/gang-KIND.json (the banks, so
other generators keep off them and bin/build scrap leaves them alone). See docs/gang.md.
"""
import json
import math
import os
import signal
import subprocess
import sys
import time

from .paths import ROOT, RUNTIME, write_atomic

STATE = RUNTIME / "gang.json"
LOG = RUNTIME / "logs" / "gang.log"
DEPOTS = ROOT / "config" / "depots.json"
PLANS = ROOT / "plans"
QUEUE = ROOT / "config" / "build-queue.json"
HEAD = 10                # plans at the head of the build queue: their ground is not stood on

# Read from the game (prototypes, 2.1.25): character mining_speed 0.5, ore mining_time 1,
# stone furnace speed 1, plate recipes 3.2 s, furnace 90 kW, coal 4 MJ, reach 10, ore reach 2.7.
MINE_PER_S = 0.5
SMELT_S = 3.2
COAL_PER_FURNACE_S = 0.09 / 4
REACH = 10.0
ORE_REACH = 2.4          # crew.lua mines within resource reach - 0.3
RUN = 9.0                # tiles a second
DETOUR = 1.3

KINDS = {
    # ore entity, what the bank makes, ore per product, furnaces per settler
    "iron": {"ore": "iron-ore", "product": "iron-plate", "per": 1, "furnaces": 1.6},
    "copper": {"ore": "copper-ore", "product": "copper-plate", "per": 1, "furnaces": 1.6},
    "stone": {"ore": "stone", "product": "stone-brick", "per": 2, "furnaces": 0.8},
    "coal": {"ore": "coal", "product": None, "per": 1, "furnaces": 0},
}
GANG = 5                 # settlers in a gang: their bank of 8 furnaces is within reach of all
K = 25                   # ore mined per round: plates never sit in a furnace longer than 50 s
MIN_ORE = 1500           # ore a stand must have in reach (50 minutes of mining)
NEST_GAP = 80            # tiles kept from every known nest (the order was 60 or more)
FURNACE_REACH = 7.8      # stand to the centre of every furnace of the gang (feed looks 8 tiles around the stand)
CHEST_REACH = 9.3
FEED = 8.0
STEPS = [5, 20, 50, 100, 200, 400, 800, 1600]
UPS_MIN = 57.0
RTT_MAX = 0.5
UPS_SECONDS = 20
SETTLE = 150             # seconds a batch works before it is measured
CYCLES = 12              # rounds in one order
LOW, HIGH = 14, 30       # queue below LOW: somebody replaced it (or it failed); below HIGH: top up
PASS = 5                 # seconds between two looks
MAX_DEATHS = 8
FEED_WALK = 200          # tiles a feeder's settler walks to its chest at most
COAL_GANGS = 2           # gangs one coal carrier fuels

A = ["あき", "はる", "なつ", "ふゆ", "ゆき", "まさ", "よし", "かず", "たか", "ひろ", "とも", "のぶ", "てる",
     "みち", "やす", "しげ", "ただ", "とし", "かつ", "ひで", "さだ", "くに", "みつ", "もと", "なお", "きよ"]
B = ["お", "と", "や", "き", "ひこ", "のり", "すけ", "ひさ", "なり", "ろう", "のすけ", "たろう", "じろう", "ひと",
     "ゆき", "まさ", "かず", "ひろ", "たか", "みつ", "あき", "はる", "とも", "のぶ"]


def names(count, taken=()):
    """Japanese given names for the settlers, none of them in `taken`."""
    taken, out = set(taken), []
    for b in B:
        for a in A:
            n = a + b
            if a != b and n not in taken:
                out.append(n)
                taken.add(n)
                if len(out) == count:
                    return out
    raise SystemExit(f"only {len(out)} names for {count} settlers: add syllables to gang.A / gang.B")


def log(text):
    line = f"{time.strftime('%H:%M:%S')} {text}"
    print(line, flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


# --- the ground ---------------------------------------------------------------------------

class Ground:
    """What the planner knows: ore {tile: (name, amount)}, blocked tiles (buildings, water,
    planned spots, trees), nests [(x, y)], and what earlier gangs took."""

    def __init__(self, ore, blocked=(), nests=(), soft=(), turrets=()):
        self.ore = dict(ore)
        self.blocked = set(blocked)
        # Planned but not built, and the plan is not among the first of the build queue: a
        # settler may stand there (it is moved when the plan comes up), a furnace may not.
        self.soft = set(soft) - self.blocked
        self.turrets = [tuple(t) for t in turrets]
        self.nests = [tuple(n) for n in nests]
        self.taken = set()      # bank footprints, depot stands, settler stands
        self.claimed = {}       # ore tile -> settlers that mine it

    def free(self, t):
        """Ground for a furnace or a chest."""
        return t not in self.blocked and t not in self.taken and t not in self.soft

    def standable(self, t):
        return t not in self.blocked and t not in self.taken

    def guarded(self, x, y, within=150):
        """Is a gun turret of ours within `within` tiles?"""
        return any((x - tx) ** 2 + (y - ty) ** 2 <= within ** 2 for tx, ty in self.turrets)

    def safe(self, x, y):
        return all((x - nx) ** 2 + (y - ny) ** 2 >= NEST_GAP ** 2 for nx, ny in self.nests)

    def share(self, t, name, more=None):
        """Ore a settler on tile t can count on: every tile in reach, split with those who
        already mine it (`more`: tiles the gang being planned has taken, {tile: settlers})."""
        more = more or {}
        return sum(self.ore[n][1] / (1 + self.claimed.get(n, 0) + more.get(n, 0)) for n in self.reach(t, name))

    def reach(self, t, name):
        """Ore tiles of that kind a settler standing on tile t mines."""
        out = []
        for dx in range(-2, 3):
            for dy in range(-2, 3):
                if dx * dx + dy * dy <= ORE_REACH ** 2:
                    n = (t[0] + dx, t[1] + dy)
                    if self.ore.get(n, ("", 0))[0] == name:
                        out.append(n)
        return out

    def open(self, t, cap=300):
        """Can a walker get away from tile t (a flood of `cap` free tiles)?"""
        if t in self.blocked:
            return False
        seen, frontier = {t}, [t]
        while frontier and len(seen) < cap:
            x, y = frontier.pop()
            for n in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                if n not in seen and n not in self.blocked:
                    seen.add(n)
                    frontier.append(n)
        return len(seen) >= cap

    def take(self, gang):
        self.taken.update(map(tuple, gang["tiles"]))
        for s in gang["stands"]:
            t = (math.floor(s[0]), math.floor(s[1]))
            self.taken.add(t)
            for n in self.reach(t, gang["ore"]):
                self.claimed[n] = self.claimed.get(n, 0) + 1


def queue_head(count=HEAD):
    """The plans the foreman is at: the first of config/build-queue.json."""
    try:
        return json.loads(QUEUE.read_text(encoding="utf-8"))[:count]
    except (OSError, ValueError):
        return None


def plan_tiles(head=None, skip_plans=tuple(f"gang-{k}" for k in ("iron", "copper", "stone", "coal"))):
    """(hard, soft) tiles of plans/: hard are those of the plans in `head` (every plan when the
    queue cannot be read), soft those of all other plans."""
    from .oil import footprint
    hard, soft = set(), set()
    for path in sorted(PLANS.glob("*.json")):
        if path.stem in skip_plans:
            continue
        try:
            into = hard if head is None or path.stem in head or path.stem.startswith("gang-") else soft
            for e in json.loads(path.read_text(encoding="utf-8")).get("entities", []):
                into.update(footprint(e))
        except (ValueError, KeyError):
            continue
    return hard, soft


def load_ground():
    """The ground from runtime/world.db and plans/ (our own gang plans are not in the way:
    their tiles come back through the state)."""
    from . import atlas, world
    w = world.World()
    hard, soft = plan_tiles(queue_head())
    blocked = set(w.solid) | set(w.water) | hard
    nests = [(n["x"], n["y"]) for n in live_nests(atlas.nests(w.db))]
    turrets = [(x, y) for x, y in w.db.execute("select x, y from entity where name = 'gun-turret' and force = 'player'")]
    patches = [dict(zip(("id", "name", "amount", "x1", "y1", "x2", "y2", "cx", "cy"), row)) for row in w.db.execute(
        "select id, name, amount, x1, y1, x2, y2, cx, cy from patch where kind = 'ore' or name in "
        "('iron-ore', 'copper-ore', 'stone', 'coal')")]
    w.db.close()
    return Ground(w.ore, blocked, nests, soft, turrets), patches


def live_nests(nests):
    """Nests bin/threat still lists (runtime/threat.json is written by the director); the map
    database keeps spawners that were killed until the ground is scanned again."""
    try:
        seen = json.loads((RUNTIME / "threat-nests.json").read_text(encoding="utf-8"))
        return [n for n in nests if any(math.dist((n["x"], n["y"]), (s["x"], s["y"])) < 40 for s in seen)] or nests
    except (OSError, ValueError, KeyError):
        return nests


# --- one gang -----------------------------------------------------------------------------

def gang_at(ground, kind, cx, cy, size):
    """A gang around tile (cx, cy), or None when the ground does not allow it: `size` stands on
    free tiles with ore in reach, furnaces on free 2x2 spots and two chests that every stand
    reaches, a free tile where a builder stands next to the chests. Furnaces and chests go on
    ground without ore where there is some."""
    spec = KINDS[kind]
    if not ground.safe(cx, cy):
        return None
    cands = []
    for x in range(cx - 5, cx + 6):
        for y in range(cy - 5, cy + 6):
            if ground.standable((x, y)) and ground.reach((x, y), spec["ore"]):
                cands.append((x, y))
    if len(cands) < size:
        return None
    claimed, stands, total = {}, [], 0
    for _ in range(size):
        best, best_ore = None, 0
        for t in cands:
            if any(abs(t[0] - s[0]) + abs(t[1] - s[1]) < 2 for s in stands):
                continue
            amount = ground.share(t, spec["ore"], claimed)
            if amount > best_ore:
                best, best_ore = t, amount
        if best is None or best_ore < MIN_ORE:
            return None
        stands.append(best)
        for n in ground.reach(best, spec["ore"]):
            claimed[n] = claimed.get(n, 0) + 1
        total += round(best_ore)
    centres = [(s[0] + 0.5, s[1] + 0.5) for s in stands]
    mx, my = sum(p[0] for p in centres) / size, sum(p[1] for p in centres) / size
    used = set(stands)

    walkers = [s for s in stands if ground.open(s)]
    if not walkers:
        return None
    stands.sort(key=lambda s: s != walkers[0])  # the founder walks in: it gets a stand with a way out
    founder = stands[0]

    def ok(t):
        # Not next to the founder: it walks in and stops up to 0.4 tiles off its spot, then
        # places the furnaces. The others are spawned on the centre of their tile.
        # Planned ground that is not at the head of the queue is used last (see clear_plans).
        return ground.standable(t) and t not in used and not (abs(t[0] - founder[0]) < 2 and abs(t[1] - founder[1]) < 2)

    def rank(tiles, p):
        return (sum(1 for t in tiles if t in ground.soft), sum(1 for t in tiles if t in ground.ore), math.dist(p, (mx, my)))

    furnaces = []
    need = math.ceil(spec["furnaces"] * size)
    if need:
        spots = []
        for x in range(math.floor(mx) - 9, math.floor(mx) + 9):
            for y in range(math.floor(my) - 9, math.floor(my) + 9):
                tiles = [(x, y), (x + 1, y), (x, y + 1), (x + 1, y + 1)]
                p = (x + 1.0, y + 1.0)
                if all(ok(t) for t in tiles) and all(math.dist(p, c) <= FURNACE_REACH for c in centres):
                    spots.append((rank(tiles, p), p, tiles))
        for _, p, tiles in sorted(spots):
            if all(t not in used for t in tiles):
                furnaces.append(p)
                used.update(tiles)
                if len(furnaces) == need:
                    break
        if len(furnaces) < need:
            return None
    chests, depot = [], None
    spots = []
    for x in range(math.floor(mx) - 9, math.floor(mx) + 10):
        for y in range(math.floor(my) - 9, math.floor(my) + 10):
            p = (x + 0.5, y + 0.5)
            if ok((x, y)) and all(math.dist(p, c) <= CHEST_REACH for c in centres):
                spots.append((rank([(x, y)], p), (x, y)))
    spots = [t for _, t in sorted(spots)]
    reachable = set(spots)
    for c in spots[:60]:
        for d in ((c[0] + 1, c[1]), (c[0] - 1, c[1]), (c[0], c[1] + 1), (c[0], c[1] - 1)):
            if not ok(d) or not ground.open(d):
                continue
            second = [(d[0] + i, d[1] + j) for i in (-1, 0, 1) for j in (-1, 0, 1)
                      if (d[0] + i, d[1] + j) in reachable and (d[0] + i, d[1] + j) not in (c, d)]
            chests, depot = [c] + second[:1], d
            break
        if depot:
            break
    if not depot:
        return None
    used.update(chests)
    used.add(depot)
    soft = [t for t in list(stands) + sorted(used) if t in ground.soft]
    things = furnaces + [(c[0] + 0.5, c[1] + 0.5) for c in chests]
    fx = sum(p[0] for p in (furnaces or things)) / len(furnaces or things)
    fy = sum(p[1] for p in (furnaces or things)) / len(furnaces or things)
    radius = max(math.dist((fx, fy), p) for p in (furnaces or things)) + 0.6
    return {"kind": kind, "ore": spec["ore"], "product": spec["product"], "furnaces": furnaces,
            "chests": [(c[0] + 0.5, c[1] + 0.5) for c in chests], "depot_stand": (depot[0] + 0.5, depot[1] + 0.5),
            "tiles": sorted(used - set(stands)),
            "centre": (round(fx, 2), round(fy, 2)), "radius": round(radius, 2),
            "stands": [(s[0] + 0.5, s[1] + 0.5) for s in stands], "ore_left": total, "soft": len(soft),
            "box": (min(p[0] for p in things) - 1.1, min(p[1] for p in things) - 1.1,
                    max(p[0] for p in things) + 1.1, max(p[1] for p in things) + 1.1)}


def plan_gangs(ground, patches, kind, settlers, size=GANG):
    """Gangs for `settlers` settlers of one kind, patch by patch in the order given (sweeping
    each patch). The ground remembers what they take."""
    spec, out, left = KINDS[kind], [], settlers
    for patch in patches:
        if patch["name"] != spec["ore"]:
            continue
        y = patch["y1"] - 4
        while y < patch["y2"] + 5 and left > 0:
            x = patch["x1"] - 4
            while x < patch["x2"] + 5 and left > 0:
                n = min(size, left)
                g = gang_at(ground, kind, x, y, n) or (n > 3 and gang_at(ground, kind, x, y, 3))
                if g:
                    g["patch"] = patch["id"]
                    ground.take(g)
                    out.append(g)
                    left -= len(g["stands"])
                x += 3
            y += 3
    return out


def side_stand(ground, name, near, need, used=()):
    """The nearest free, safe ore tile of `name` with `need` ore in reach: where a founder mines
    stone or a carrier coal."""
    best, best_d = None, None
    for t, (ore, _) in ground.ore.items():
        if ore != name or not ground.free(t) or t in used:
            continue
        d = (t[0] + 0.5 - near[0]) ** 2 + (t[1] + 0.5 - near[1]) ** 2
        if best_d is not None and d >= best_d:
            continue
        if t in ground.soft or not ground.safe(*t) or ground.share(t, name) < need or not ground.open(t):
            continue
        best, best_d = t, d
    return best and (best[0] + 0.5, best[1] + 0.5)


# --- jobs (commands of lua/modules/crew.lua) ------------------------------------------------

def feed_cycle(g, stand):
    """One round of a feeder's settler: mine, carry the ore to the feeder chests of the smelting
    array (no walk when the chest is in reach of the stand), come back."""
    drop = g["feed"]["drops"][f"{stand[0]},{stand[1]}"]
    cmds = [{"type": "walk", "x": stand[0], "y": stand[1], "radius": 0.3},
            {"type": "mine", "name": g["ore"], "count": drop["count"]}]
    for at, chests in drop["stops"]:
        if at:
            cmds.append({"type": "walk", "x": at[0], "y": at[1], "radius": 1.5})
        cmds += [{"type": "store", "x": c[0], "y": c[1], "item": g["ore"], "skip": True} for c in chests]
    return cmds


def cycle(g, stand):
    """One round of a settler. Nothing in it walks when the settler stands where it should."""
    if g.get("feed"):
        return feed_cycle(g, stand)
    cmds = [{"type": "walk", "x": stand[0], "y": stand[1], "radius": 0.3},
            {"type": "mine", "name": g["ore"], "count": K}]
    if g["furnaces"]:
        # Around the stand, not the bank: every furnace found is in reach, a neighbour gang's too.
        cmds.append({"type": "collect", "x": stand[0], "y": stand[1], "radius": FEED, "entity": "stone-furnace"})
        cmds.append({"type": "feed", "x": stand[0], "y": stand[1], "radius": FEED, "entity": "stone-furnace",
                     "item": g["ore"], "give": 5, "max": 30})
    for c in g["chests"]:
        cmds.append({"type": "store", "x": c[0], "y": c[1], "item": g["product"] or g["ore"], "skip": True})
    return cmds


def work(g, stand, rounds=CYCLES):
    one = cycle(g, stand)
    return one * max(rounds, -(-(HIGH + 2) // len(one)))


def plan_feed(ground, feeders, settlers, per=2):
    """Gangs that fill the feeder chests of a smelting array ([{item, chest, stand}]): each
    settler stands on the free tile with that ore in reach nearest to its feeder. Within reach of
    the chest it never walks; otherwise it mines a load big enough that the walk is a twentieth
    of the round (25..400 ore) and stores it in its feeder and, what does not fit, the next ones."""
    by_item = {}
    for f in feeders:
        by_item.setdefault(f["item"], []).append(f)
    jobs = []
    for k in range(per):
        for f in feeders:
            jobs.append(f)
    jobs = jobs[:settlers]
    used, out = set(), {}
    for f in jobs:
        item, chest = f["item"], tuple(f["chest"])
        best, best_d = None, None
        for t, (ore, _) in ground.ore.items():
            if ore != item:
                continue
            for dx in (-2, -1, 0, 1, 2):
                for dy in (-2, -1, 0, 1, 2):
                    c = (t[0] + dx, t[1] + dy)
                    d = (c[0] + 0.5 - chest[0]) ** 2 + (c[1] + 0.5 - chest[1]) ** 2
                    if (best_d is None or d < best_d) and c not in used and ground.standable(c) \
                            and not any(abs(c[0] - u[0]) + abs(c[1] - u[1]) < 2 for u in used) \
                            and ground.safe(*c) and ground.share(c, item) >= MIN_ORE * 2 // 3 \
                            and (d <= CHEST_REACH ** 2 or ground.open(c)):   # spawned on the spot: no way out needed
                        best, best_d = c, d
        if best is None or math.sqrt(best_d) > FEED_WALK:
            continue   # no ore near enough: this feeder gets nobody
        used.add(best)
        for n in ground.reach(best, item):
            ground.claimed[n] = ground.claimed.get(n, 0) + 1
        stand = (best[0] + 0.5, best[1] + 0.5)
        far = math.sqrt(best_d)
        if far <= CHEST_REACH:
            drop = {"count": K, "stops": [[None, [list(chest)]]]}
        else:
            trip = 2 * far * DETOUR / RUN
            others = sorted((o for o in by_item[item] if tuple(o["chest"]) != chest),
                            key=lambda o: math.dist(o["chest"], chest))[:3]
            drop = {"count": max(K, min(400, math.ceil(trip * 10 / 25) * 25)),
                    "stops": [[list(o["stand"]), [list(o["chest"])]] for o in [f] + others]}
        key = (item, round(stand[0] / 12), round(stand[1] / 12), far <= CHEST_REACH)
        g = out.setdefault(key, {"kind": "feed", "ore": item, "product": None, "furnaces": [], "chests": [],
                                 "tiles": [], "stands": [], "feed": {"drops": {}}, "soft": 0, "ore_left": 0,
                                 "depot_stand": stand, "far_walk": round(far)})
        g["stands"].append(stand)
        g["feed"]["drops"][f"{stand[0]},{stand[1]}"] = drop
        g["soft"] += best in ground.soft
        g["ore_left"] += round(ground.share(best, item))
    gangs = []
    for g in out.values():
        xs, ys = [p[0] for p in g["stands"]], [p[1] for p in g["stands"]]
        g["centre"] = (round(sum(xs) / len(xs), 2), round(sum(ys) / len(ys), 2))
        g["radius"] = 1
        g["box"] = (xs[0] - 0.4, ys[0] - 0.4, xs[0] + 0.4, ys[0] + 0.4)
        ground.take(g)
        gangs.append(g)
    return gangs


def found(g, stand, stone_stand, missing, items):
    """The founder's errand: stone for the furnaces that are missing, craft, walk in, place."""
    need = len(missing) - items.get("stone-furnace", 0)
    cmds = []
    if need > 0:
        stone = need * 5 - items.get("stone", 0)
        if stone > 0:
            cmds += [{"type": "walk", "x": stone_stand[0], "y": stone_stand[1], "radius": 0.3},
                     {"type": "mine", "name": "stone", "count": stone}]
        cmds.append({"type": "craft", "recipe": "stone-furnace", "count": need})
    cmds.append({"type": "walk", "x": stand[0], "y": stand[1], "radius": 0.3})
    cmds += [{"type": "place", "item": "stone-furnace", "x": x, "y": y} for x, y in missing]
    return cmds


def chest_errand(g, stand, spot, source=None):
    """Craft an iron chest from eight plates (the gang's own, or fetched from `source`: the
    chest of an iron gang) and set it down."""
    cmds = []
    if source:
        cmds += [{"type": "walk", "x": source[0], "y": source[1], "radius": 4},
                 {"type": "take", "x": source[0], "y": source[1], "item": "iron-plate", "count": 8, "need": True}]
    cmds.append({"type": "craft", "recipe": "iron-chest", "count": 1})
    cmds.append({"type": "walk", "x": stand[0], "y": stand[1], "radius": 0.3})
    cmds.append({"type": "place", "item": "iron-chest", "x": spot[0], "y": spot[1]})
    return cmds


GUARD_PER = 10           # settlers per guard at a site far from every turret
GUARD_FAR = 150          # tiles to the nearest gun turret beyond which a site gets guards
MAGAZINES = 20
GUARD_IRON = 30 + 4 * MAGAZINES   # submachine gun: 10 gears + 10 plates (+ 5 copper); a magazine: 4 plates
HOLD = {"type": "wait", "ticks": 72000}


def guard_job(g, post, copper, armed=False):
    """A guard: five copper plates from a depot, the iron from the gang's chest, a submachine
    gun and magazines crafted by hand, then it stands at its post (crew.lua shoots for it)."""
    cmds = []
    if not armed:
        if copper:
            cmds += [{"type": "walk", "x": copper["stand"][0], "y": copper["stand"][1], "radius": 1},
                     {"type": "take", "x": copper["chest"][0], "y": copper["chest"][1], "item": "copper-plate",
                      "count": 5, "need": True}]
        chest = g["chests"][0]
        cmds += [{"type": "walk", "x": g["depot_stand"][0], "y": g["depot_stand"][1], "radius": 3},
                 {"type": "take", "x": chest[0], "y": chest[1], "item": "iron-plate", "count": GUARD_IRON, "need": True},
                 {"type": "craft", "recipe": "submachine-gun", "count": 1},
                 {"type": "craft", "recipe": "firearm-magazine", "count": MAGAZINES},
                 {"type": "arm"}]
    return cmds + [{"type": "walk", "x": post[0], "y": post[1], "radius": 1}, dict(HOLD), dict(HOLD)]


def guard_post(ground, g, used=()):
    """A free tile with a way out, three to ten tiles from the gang's bank."""
    cx, cy = math.floor(g["centre"][0]), math.floor(g["centre"][1])
    best = None
    for x in range(cx - 10, cx + 11):
        for y in range(cy - 10, cy + 11):
            d = math.dist((x, y), (cx, cy))
            if 3 <= d <= 10 and ground.free((x, y)) and (x, y) not in ground.ore and (x, y) not in used \
                    and (best is None or d < best[0]) and ground.open((x, y)):
                best = (d, (x + 0.5, y + 0.5))
    return best and best[1]


COAL_STOCK_S = 1200      # a carrier brings what its furnaces burn in this time, and half as much again
HOME_PLATES = 3000       # plates a carrier takes home from a gang's chest per round


def coal_numbers(coal_stand, gangs):
    """How much a carrier mines per round and how full it keeps the furnaces. The round is long
    (most of it is mining): the carrier walks far, so it carries a lot at a time."""
    furnaces = sum(len(g["furnaces"]) for g in gangs)
    legs = [coal_stand] + [g["depot_stand"] for g in gangs] + [coal_stand]
    walk = sum(math.dist(a, b) for a, b in zip(legs, legs[1:])) * DETOUR / RUN
    burn = furnaces * COAL_PER_FURNACE_S
    if burn * 1.5 >= MINE_PER_S * 0.9:
        raise ValueError(f"{furnaces} furnaces are too many for one coal carrier")
    count = min(45 * furnaces, max(20, math.ceil(burn * COAL_STOCK_S * 1.5)))
    seconds = count / MINE_PER_S + walk
    return {"count": count, "seconds": round(seconds), "keep": 40, "walk": round(walk), "furnaces": furnaces}


def coal_round(coal_stand, gangs, count, keep, home=None):
    """Mine coal, walk to each gang and top its furnaces up to `keep`. With `home` (a depot
    stand and its chests at the base) the carrier takes the gang's plates back with it."""
    cmds = [{"type": "walk", "x": coal_stand[0], "y": coal_stand[1], "radius": 0.3}]
    if count > 0:
        cmds.append({"type": "mine", "name": "coal", "count": count})
    for g in gangs:
        # Anywhere within six tiles will do (the chests are then in reach; refuel walks up to
        # each furnace itself): a spot hemmed in by furnaces is not asked for.
        cmds.append({"type": "walk", "x": g["depot_stand"][0], "y": g["depot_stand"][1], "radius": 6})
        if home and g["product"] == "iron-plate":
            for c in g["chests"]:
                cmds.append({"type": "take", "x": c[0], "y": c[1], "item": "iron-plate", "count": HOME_PLATES})
        cmds.append({"type": "refuel", "x": g["centre"][0], "y": g["centre"][1], "radius": g["radius"],
                     "min": keep, "give": 10 if keep > 10 else keep})
    if home and any(g["product"] == "iron-plate" for g in gangs):
        cmds.append({"type": "walk", "x": home["stand"][0], "y": home["stand"][1], "radius": 1})
        for c in home["chests"]:
            cmds.append({"type": "store", "x": c[0], "y": c[1], "item": "iron-plate", "skip": True})
    return cmds


def coal_work(coal_stand, gangs, first=False, have=0, home=None):
    """A carrier's rounds. `first`: two short rounds before them (twelve coal a furnace, less what
    it carries already, then twenty), so new furnaces do not wait a whole round for fuel."""
    n = coal_numbers(coal_stand, gangs)
    cmds = []
    if first:   # short rounds first: each brings more than is burnt until the next arrives
        cmds = coal_round(coal_stand, gangs, 12 * n["furnaces"] - have, 12, home) \
            + coal_round(coal_stand, gangs, 20 * n["furnaces"], 25, home)
    return cmds + coal_round(coal_stand, gangs, n["count"], n["keep"], home) * 2


def numbers(kind, size=GANG):
    """Plates a minute per settler of a gang, and what it costs."""
    spec = KINDS[kind]
    furnaces = math.ceil(spec["furnaces"] * size)
    mined = MINE_PER_S * 60 * 0.98                      # the hand-over takes a few ticks per round
    smelt = furnaces / SMELT_S * 60 / size if furnaces else None
    made = mined / spec["per"] if not furnaces else min(mined / spec["per"], smelt)
    coal = furnaces * COAL_PER_FURNACE_S * 60 / size
    return {"ore": round(mined, 1), "product": round(made, 1), "furnaces": furnaces,
            "coal": round(coal, 2), "carriers": round(coal / (MINE_PER_S * 60 * 0.8), 3), "stone": furnaces * 5}


# --- the game -----------------------------------------------------------------------------

def tick():
    from . import rcon
    return int(rcon.lua("rcon.print(game.tick)").strip())


def measure(seconds=UPS_SECONDS):
    """UPS as game ticks over wall-clock seconds between two reads, and the RCON round trip."""
    t0 = time.time()
    a = tick()
    t1 = time.time()
    time.sleep(seconds)
    t2 = time.time()
    b = tick()
    t3 = time.time()
    return {"ups": round((b - a) / (((t2 + t3) - (t0 + t1)) / 2), 2), "rtt": round(max(t1 - t0, t3 - t2), 3)}


LOOK = r'''
local q = helpers.json_to_table([==[
%s]==])
local s, out = game.surfaces[1], {}
for i, g in ipairs(q) do
  local r = {f = {}, c = {}}
  for _, e in pairs(s.find_entities_filtered{area = {{g[1], g[2]}, {g[3], g[4]}}, force = "player",
      name = {"stone-furnace", "iron-chest"}}) do
    if e.name == "stone-furnace" then
      r.f[#r.f + 1] = {e.position.x, e.position.y, e.products_finished, e.get_fuel_inventory().get_item_count()}
    else
      local inv = e.get_inventory(defines.inventory.chest)
      r.c[#r.c + 1] = {e.position.x, e.position.y, inv.get_item_count(), inv.is_full() and 1 or 0}
    end
  end
  out[i] = r
end
rcon.print(helpers.table_to_json({tick = game.tick, gangs = out}))
'''


def _list(v):
    return v if isinstance(v, list) else []


def look(gangs):
    """What stands of each gang's bank (one bounded search per bank: its own few tiles)."""
    from . import rcon
    if not gangs:
        return {"tick": tick(), "gangs": []}
    out = json.loads(rcon.lua(LOOK % json.dumps([list(g["box"]) for g in gangs])))
    seen = []
    for g, r in zip(gangs, _list(out.get("gangs"))):
        mine = {(round(x, 1), round(y, 1)) for x, y in list(g["furnaces"]) + list(g["chests"])}
        f = [tuple(f) for f in _list(r.get("f")) if (round(f[0], 1), round(f[1], 1)) in mine]
        c = [tuple(c) for c in _list(r.get("c")) if (round(c[0], 1), round(c[1], 1)) in mine]
        seen.append({"f": f, "c": c, "made": sum(x[2] for x in f), "fuel": sum(x[3] for x in f)})
    out["gangs"] = seen
    return out


def spawn_with(name, at, cmds):
    """Spawn and order in one command, so the director never sees the settler idle."""
    from . import crew, rcon
    return rcon.lua(
        f'local ok = remote.call("claude", "call", "crew", "spawn", "{name}", {at[0]}, {at[1]}) '
        f'rcon.print(ok .. " " .. remote.call("claude", "call", "crew", "order", "{name}", '
        f'{crew._lua_value(cmds)}, false, false))').strip()


# --- state --------------------------------------------------------------------------------

def load_state():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"targets": {}, "gangs": [], "carriers": {}, "curve": [], "errors": [], "limit": None,
                "history": [], "deaths": {}, "guards": {}, "avoid": []}


def save_state(state):
    write_atomic(STATE, json.dumps(state, ensure_ascii=False, indent=1) + "\n")


def alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def ground_for(state):
    ground, patches = load_ground()
    for g in state["gangs"]:
        if g.get("retired"):
            ground.taken.update(map(tuple, g["tiles"]))   # its furnaces and chests still stand
        else:
            ground.take(g)
    ground.taken.update(map(tuple, state.get("avoid", [])))
    for c in state.get("guards", {}).values():
        ground.taken.add((math.floor(c["post"][0]), math.floor(c["post"][1])))
    for c in state["carriers"].values():
        ground.taken.add((math.floor(c["stand"][0]), math.floor(c["stand"][1])))
    for g in state["gangs"]:
        if g.get("stone_stand"):
            ground.taken.add((math.floor(g["stone_stand"][0]), math.floor(g["stone_stand"][1])))
    return ground, patches


def order_patches(patches, wanted=None):
    """The patches to settle: those asked for, in that order; otherwise the biggest first."""
    if wanted:
        by = {p["id"]: p for p in patches}
        return [by[i] for i in wanted if i in by]
    return sorted(patches, key=lambda p: -p["amount"])


def save_plans(state):
    """plans/gang-KIND.json: every bank, so other generators keep off and scrap leaves them."""
    for kind in KINDS:
        entities = []
        for g in state["gangs"]:
            if g["kind"] == kind and not g.get("retired"):
                entities += [{"item": "stone-furnace", "x": x, "y": y} for x, y in g["furnaces"]]
                entities += [{"item": "iron-chest", "x": x, "y": y} for x, y in g["chests"]]
        path = PLANS / f"gang-{kind}.json"
        if entities or path.exists():
            write_atomic(path, json.dumps({
                "name": f"gang-{kind}",
                "description": "Banks of the hand-mining gangs (agent/gang.py): the settlers place them themselves.",
                "entities": entities}, indent=1) + "\n")


def register_depot(g, chest):
    """Write a gang's chest into config/depots.json (the builders pay from it)."""
    have = json.loads(DEPOTS.read_text(encoding="utf-8"))
    if any(tuple(d["chest"]) == tuple(chest) for d in have):
        return False
    have.append({"item": g["product"] or g["ore"], "chest": list(chest), "stand": list(g["depot_stand"]), "gang": g["id"]})
    write_atomic(DEPOTS, json.dumps(have, ensure_ascii=False, indent=1) + "\n")
    return True


def known_names():
    """Names other parts of the crew use."""
    from . import assault, build, quartermaster
    roster = json.loads((ROOT / "config" / "roster.json").read_text(encoding="utf-8"))
    return set(build.NAMES) | set(build.HELPERS) | set(roster) | set(quartermaster.HAULERS) \
        | set(assault.NAMES) | set(assault.WAVE_NAMES)


def home_depot():
    """Where carriers hand in the plates they bring from the gangs: the builders' iron chests at
    the head of the iron lane (agent/supply.py), all in reach of one stand."""
    from . import supply
    chests = [d for d in supply.depots()]
    stand = chests[len(chests) // 2]["stand"]
    return {"stand": stand, "chests": [d["chest"] for d in chests if math.dist(d["chest"], stand) <= 8]}


def copper_depot():
    """A builders' depot that holds copper plates (not one of the old ones)."""
    for d in json.loads(DEPOTS.read_text(encoding="utf-8")):
        if d.get("item") == "copper-plate" and not d.get("old"):
            return {"chest": d["chest"], "stand": d["stand"]}


# --- the supervisor -------------------------------------------------------------------------

class Supervisor:
    def __init__(self, state):
        self.state = state
        self.next_note = {}

    def note(self, key, text, every=300):
        """Log a recurring trouble once in a while, and keep the last of each for status."""
        now = time.time()
        if now >= self.next_note.get(key, 0):
            self.next_note[key] = now + every
            log(text)
            errors = self.state["errors"]
            errors.append({"at": time.strftime("%H:%M:%S"), "text": text})
            del errors[:-40]

    def members(self, kind=None):
        return [(g, i, n) for g in self.state["gangs"] if not g.get("retired") and (kind is None or g["kind"] == kind)
                for i, n in enumerate(g["members"])]

    def count(self, kind=None):
        return len(self.members(kind))

    # growing ---------------------------------------------------------------------------

    def add(self, kind, settlers, wanted):
        """Plan and spawn gangs for `settlers` more settlers. Returns how many were added."""
        from . import crew
        state = self.state
        ground, patches = ground_for(state)
        gangs = plan_gangs(ground, order_patches(patches, wanted), kind, settlers)
        if not gangs:
            self.note(("ground", kind), f"{kind}: no free ore tiles left for another gang on the patches {wanted or 'charted'}")
            return 0
        status = crew.status()
        taken = set(status) | known_names() | {n for _, _, n in self.members()} | set(state["carriers"]) \
            | set(state["deaths"]) | set(state.get("guards", {}))
        pool = names(sum(len(g["stands"]) for g in gangs) + len(gangs), taken)
        used_stone = [(math.floor(g["stone_stand"][0]), math.floor(g["stone_stand"][1]))
                      for g in state["gangs"] if g.get("stone_stand")]
        added = 0
        for g in gangs:
            g["id"] = state.get("next_id", 1)
            state["next_id"] = g["id"] + 1
            g["members"] = [pool.pop(0) for _ in g["stands"]]
            g["born"] = time.time()
            g["far"] = not ground.guarded(*g["centre"], within=GUARD_FAR)
            if g["furnaces"]:
                stone = side_stand(ground, "stone", g["centre"], 5 * len(g["furnaces"]) + 100, used_stone)
                if not stone:
                    self.note("stone", "no free stone tile for a founder: the gang is not started")
                    continue
                used_stone.append((math.floor(stone[0]), math.floor(stone[1])))
                g["stone_stand"] = stone
            state["gangs"].append(g)
            save_plans(state)
            save_state(state)
            for i, name in enumerate(g["members"]):
                stand = g["stands"][i]
                if i == 0 and g["furnaces"]:
                    out = spawn_with(name, g["stone_stand"], found(g, stand, g["stone_stand"], g["furnaces"], {}) + work(g, stand))
                else:
                    out = spawn_with(name, stand, work(g, stand))
                if out != "ok ok":
                    self.note(("spawn", name), f"could not start {name}: {out}")
            added += len(g["members"])
            log(f"gang {g['id']} ({kind}, patch {g['patch']}): {len(g['members'])} settlers at "
                f"{g['centre'][0]:.0f},{g['centre'][1]:.0f}, {len(g['furnaces'])} furnaces, {g['ore_left']} ore in reach")
            if g["furnaces"]:
                self.fuel(g, ground, pool)
        save_state(state)
        return added

    def fuel(self, g, ground, pool):
        """Give the gang a coal carrier: one with room that mines within 80 tiles, or a new one."""
        state = self.state
        by_id = {x["id"]: x for x in state["gangs"]}
        for name, c in state["carriers"].items():
            served = [by_id[i] for i in c["gangs"] if i in by_id and not by_id[i].get("retired")]
            if len(served) < COAL_GANGS and all(math.dist(s["centre"], g["centre"]) < 80 for s in served):
                c["gangs"].append(g["id"])
                c["reissue"] = True
                return
        used = [(math.floor(c["stand"][0]), math.floor(c["stand"][1])) for c in state["carriers"].values()]
        stand = side_stand(ground, "coal", g["centre"], 1500, used)
        if not stand:
            self.note("coal", "no free coal tile for a carrier: the furnaces of the new gang get no fuel")
            return
        name = pool.pop(0)
        state["carriers"][name] = {"stand": stand, "gangs": [g["id"]], "born": time.time()}
        out = spawn_with(name, stand, coal_work(stand, [g], first=True))
        if out != "ok ok":
            self.note(("spawn", name), f"could not start {name}: {out}")
        log(f"coal carrier {name} at {stand[0]:.0f},{stand[1]:.0f} for gang {g['id']}")

    # looking after -----------------------------------------------------------------------

    def tend(self):
        """One pass over everybody: respawn, restart, top up, chests, depots."""
        from . import crew
        state = self.state
        t0 = time.time()
        status = crew.status()
        rtt = time.time() - t0
        state["rtt"] = round(rtt, 3)
        gangs = [g for g in state["gangs"] if not g.get("retired")]
        seen = look(gangs)
        now = time.time()
        made = 0
        for g, r in zip(gangs, seen["gangs"]):
            g["built"] = len(r["f"])
            g["made"] = r["made"]
            g["fuel"] = r["fuel"]
            g["stock"] = sum(c[2] for c in r["c"])
            made += r["made"]
            standing = {(round(f[0], 1), round(f[1], 1)) for f in r["f"]}
            missing = [f for f in g["furnaces"] if (round(f[0], 1), round(f[1], 1)) not in standing]
            chests = {(round(c[0], 1), round(c[1], 1)): c for c in r["c"]}
            g["chests_up"] = [list(k) for k in chests]
            g["full"] = bool(chests) and all(c[3] for c in chests.values())
            for c in chests:
                if register_depot(g, c):
                    log(f"gang {g['id']}: chest at {c[0]},{c[1]} is a depot now")
            want_chest = None
            for spot in g["chests"]:
                key = (round(spot[0], 1), round(spot[1], 1))
                if key not in chests:
                    if all(c[3] for c in chests.values()):   # none yet, or every one is full
                        want_chest = spot
                    break
            for i, name in enumerate(g["members"]):
                stand = g["stands"][i]
                w = status.get(name)
                if w is None and g.get("unborn"):
                    out = spawn_with(name, stand, work(g, stand))
                    if out != "ok ok":
                        self.note(("spawn", name), f"could not start {name}: {out}")
                    continue
                if w is None:
                    self.respawn(name, stand, work(g, stand), g)
                    continue
                items = w.get("items") or {}
                if isinstance(items, list):
                    items = {}
                broken = w.get("error") or w["queued"] < LOW
                errand = []
                if i == 0 and missing and (broken or not g.get("founding")):
                    errand = found(g, stand, g["stone_stand"], missing, items)
                    g["founding"] = True
                elif want_chest and now >= g.get("chest_next", 0):
                    if items.get("iron-plate", 0) >= 8:
                        errand = chest_errand(g, stand, want_chest)
                    elif g["kind"] != "iron" and i == len(g["members"]) - 1 and not missing:
                        source = self.plates_near(g)
                        if source:
                            errand = chest_errand(g, stand, source=source, spot=want_chest)
                    if errand:
                        g["chest_next"] = now + 90
                        want_chest = None
                        log(f"gang {g['id']}: {name} makes the chest")
                if not errand and not broken and g["furnaces"] and g["built"] and r["fuel"] == 0 \
                        and items.get(g["ore"], 0) >= 100 and w.get("doing") == "mine":
                    # No fuel in any furnace: no more ore into a dead bank until the carrier comes.
                    crew.order(name, [{"type": "wait", "ticks": 1200}] + work(g, stand), True)
                    continue
                if errand or broken:
                    if w.get("error"):
                        g["restarts"] = g.get("restarts", 0) + 1
                        if w["error"].startswith("walk:"):   # no path, or blocked: the spot cannot be reached
                            g["walk_fails"] = g.get("walk_fails", 0) + 1
                        if w["error"].startswith("mine: nothing"):
                            g["mine_fails"] = g.get("mine_fails", 0) + 1
                        self.note(("error", name), f"{name} (gang {g['id']}) stopped: {w['error']}; restarted", every=120)
                    crew.order(name, errand + work(g, stand), True)
                elif w["queued"] < HIGH:
                    crew.order(name, work(g, stand))
            if not missing:
                g["founding"] = False
            if g.pop("unborn", None):
                g["born"] = now
            if g.get("mine_fails", 0) >= 3 * len(g["members"]):
                self.note(("ore", g["id"]), f"gang {g['id']}: the ore in reach is mined out; the gang goes home")
                retire_gang(g)
            elif g.get("walk_fails", 0) >= 3:
                self.note(("walk", g["id"]), f"gang {g['id']}: its ground cannot be walked to; the gang goes home and the spot is left")
                state.setdefault("avoid", []).extend([math.floor(s[0]), math.floor(s[1])] for s in g["stands"])
                retire_gang(g)
        self.clear_plans(gangs)
        self.guards(gangs, status)
        by_id = {g["id"]: g for g in gangs}
        for name, c in list(state["carriers"].items()):
            served = [by_id[i] for i in c["gangs"] if i in by_id]
            if not served:
                continue
            w = status.get(name)
            # Only chests that stand are taken from (a take from nothing is an error).
            served = [dict(g, chests=[k for k in g["chests"] if (round(k[0], 1), round(k[1], 1)) in g.get("chests_up", [])])
                      for g in served]
            try:
                home = home_depot()
            except Exception:
                home = None
            if w is None:
                self.respawn(name, c["stand"], coal_work(c["stand"], served, first=True), None)
                continue
            items = w.get("items") if isinstance(w.get("items"), dict) else {}
            if items.get("iron-plate", 0) > 2 * HOME_PLATES:
                home = None    # the chests at home are full: no more plates until it has handed in
            if w.get("error") or w["queued"] < 2 or c.pop("reissue", None):
                if w.get("error"):
                    c["fails"] = c.get("fails", 0) + 1
                    self.note(("error", name), f"coal carrier {name} stopped: {w['error']}; restarted", every=120)
                    if w["error"].startswith("walk:") and c["fails"] >= 4:
                        # It cannot get out of where it stands: it leaves (its few coal with it)
                        # and a new carrier starts from the coal patch.
                        log(f"coal carrier {name} is walled in at {w['x']:.0f},{w['y']:.0f}: it leaves, another one comes")
                        crew.order(name, [{"type": "leave", "force": True}], True)
                        c["fails"], c["born"] = 0, time.time()
                        continue
                    if w["error"].startswith("walk:") and c["fails"] % 2 == 0:
                        self.move_carrier(name, c, served)
                crew.order(name, coal_work(c["stand"], served, first=True, have=items.get("coal", 0), home=home), True)
            elif w["queued"] < 8:
                crew.order(name, coal_work(c["stand"], served, home=home))
        history = state["history"]
        history.append([round(now), seen["tick"], made, sum(g.get("stock", 0) for g in gangs), self.count()])
        del history[:-720]
        save_state(state)
        return status

    def move_carrier(self, name, c, served):
        """A coal stand that cannot be walked to: take another one."""
        ground, _ = ground_for(self.state)
        used = [(math.floor(o["stand"][0]), math.floor(o["stand"][1])) for o in self.state["carriers"].values()]
        self.state.setdefault("avoid", []).append([math.floor(c["stand"][0]), math.floor(c["stand"][1])])
        stand = side_stand(ground, "coal", served[0]["centre"], 1500, used)
        if stand:
            log(f"coal carrier {name}: stand {c['stand']} cannot be reached; now {stand}")
            c["stand"] = stand

    def clear_plans(self, gangs):
        """Settlers who stand on the ground of a plan that has come to the head of the build
        queue go home (a builder cannot place on a character); the next batch stands elsewhere."""
        now = time.time()
        if now < self.next_note.get("plans", 0) or not any(g.get("soft") for g in gangs):
            return
        self.next_note["plans"] = now + 30
        head = queue_head()
        if head is None:
            return
        hot, _ = plan_tiles(head)
        for g in gangs:
            if g.get("soft") and not g.get("retired") and (
                    any((math.floor(s[0]), math.floor(s[1])) in hot for s in g["stands"])
                    or any(tuple(t) in hot for t in g["tiles"])):
                log(f"gang {g['id']} stands where a plan at the head of the queue builds: it clears the ground and goes home")
                retire_gang(g, hot)
        retire_carriers(self.state)

    def guards(self, gangs, status):
        """Armed workers at the sites far from every turret: one per `guard_per` settlers."""
        from . import crew
        state = self.state
        per = state.get("guard_per", GUARD_PER)
        guards = state.setdefault("guards", {})
        by_id = {g["id"]: g for g in gangs if not g.get("retired")}
        now = time.time()
        for name, c in list(guards.items()):
            g = by_id.get(c["gang"])
            w = status.get(name)
            if g is None:
                if w is not None:
                    crew.order(name, [{"type": "leave", "force": False}], True)   # the director takes its kit home
                del guards[name]
            elif w is None:
                if now - c["born"] > 20 and state["deaths"].get(name, 0) < MAX_DEATHS:
                    state["deaths"][name] = state["deaths"].get(name, 0) + 1
                    c["armed"], c["born"] = False, now
                    spawn_with(name, c["spawn"], guard_job(g, c["post"], c.get("copper")))
                    log(f"guard {name} was gone: a new one sets out for gang {g['id']}")
            else:
                if w.get("doing") == "wait" and not w.get("error"):
                    c["armed"] = True
                if (w.get("error") or not (w.get("doing") or w["queued"])) and now >= c.get("next", 0):
                    c["next"] = now + 60
                    if w.get("error"):
                        self.note(("error", name), f"guard {name} stopped: {w['error']}; sent again", every=300)
                    here = math.dist((w["x"], w["y"]), g["centre"]) < 60
                    crew.order(name, guard_job(g, c["post"], None if here else c.get("copper"), c.get("armed")), True)
                elif w["queued"] < 1 and w.get("doing") == "wait":
                    crew.order(name, [dict(HOLD), dict(HOLD)])
        if not per or self.next_note.get("guards", 0) > now:
            return
        self.next_note["guards"] = now + 60
        far = {}
        ground = None
        for g in by_id.values():
            if g["kind"] == "iron" and g.get("far") and g.get("stock", 0) >= GUARD_IRON:
                far.setdefault(g["patch"], []).append(g)
        for patch, hosts in far.items():
            settlers = sum(len(g["members"]) for g in by_id.values() if g["patch"] == patch)
            have = sum(1 for c in guards.values() if c.get("patch") == patch)
            if have >= math.ceil(settlers / per):
                continue
            ground = ground or ground_for(state)[0]
            g = hosts[have % len(hosts)]
            post = guard_post(ground, g)
            copper = copper_depot()
            if not post or not copper:
                self.note("guard", "no post or no copper depot for a guard")
                continue
            taken = set(status) | set(guards) | set(state["carriers"]) | {n for _, _, n in self.members()} | set(state["deaths"])
            name = names(1, taken | known_names())[0]
            guards[name] = {"gang": g["id"], "patch": patch, "post": post, "copper": copper,
                            "spawn": copper["stand"], "born": now, "armed": False}
            out = spawn_with(name, copper["stand"], guard_job(g, post, copper))
            log(f"guard {name} for patch {patch} (gang {g['id']}, post {post[0]:.0f},{post[1]:.0f}): {out}")

    def plates_near(self, g):
        """The chest of an iron gang that holds eight plates, nearest first."""
        best = None
        for other in self.state["gangs"]:
            if other["kind"] == "iron" and not other.get("retired") and other.get("stock", 0) >= 8:
                d = math.dist(other["centre"], g["centre"])
                if best is None or d < best[0]:
                    best = (d, other["chests"][0])
        return best and best[1]

    def respawn(self, name, at, cmds, g):
        state = self.state
        deaths = state["deaths"].get(name, 0)
        born = (g or state["carriers"].get(name) or {}).get("born", 0)
        if time.time() - born < 20:
            return
        if deaths >= MAX_DEATHS:
            self.note(("dead", name), f"{name} was lost {deaths} times: its place stays empty", every=3600)
            return
        state["deaths"][name] = deaths + 1
        out = spawn_with(name, at, cmds)
        log(f"{name} was gone (lost {deaths + 1} times): back at {at[0]:.0f},{at[1]:.0f} ({out})")

    # the run -----------------------------------------------------------------------------

    def run(self):
        state = self.state
        state["pid"] = os.getpid()
        state["stop"] = False
        save_state(state)
        log(f"supervisor up: targets {state['targets']}, {self.count()} settlers in {len(state['gangs'])} gangs")
        signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
        settle_until, before = 0, None
        while True:
            started = time.time()
            try:
                self.tend()
                now = time.time()
                total, wanted = self.count(), sum(state["targets"].values())
                if state.get("rtt", 0) > RTT_MAX:
                    self.note("rtt", f"the crew status took {state['rtt']} s: not growing")
                if settle_until and now >= settle_until:
                    settle_until = 0
                    after = measure()
                    point = {"at": time.strftime("%H:%M:%S"), "settlers": total, "carriers": len(state["carriers"]),
                             "before": before, "after": after}
                    state["curve"].append(point)
                    log(f"UPS with {total} settlers: {after['ups']} (before the batch {before['ups']}), "
                        f"RCON {after['rtt']} s, crew status {state.get('rtt')} s")
                    if after["ups"] < UPS_MIN or max(after["rtt"], state.get("rtt", 0)) > RTT_MAX:
                        state["limit"] = self.step_back()
                    save_state(state)
                elif not settle_until and total < wanted and (state.get("limit") is None or total < state["limit"]):
                    step = next((s for s in STEPS if s > total), wanted)
                    goal = min(step, wanted, state.get("limit") or wanted, state.get("step_to") or wanted)
                    if goal > total:
                        before = measure()
                        if before["ups"] < UPS_MIN or before["rtt"] > RTT_MAX:
                            self.note("slow", f"the server is at {before['ups']} UPS (RCON {before['rtt']} s) "
                                              f"with {total} settlers: not growing")
                        else:
                            added = 0
                            for kind, target in state["targets"].items():
                                room = goal - total - added
                                short = target - self.count(kind)
                                if room > 0 and short > 0:
                                    added += self.add(kind, min(room, short), state.get("patches", {}).get(kind))
                            if added:
                                state["batch"] = {"from": total, "to": total + added}
                                log(f"batch: {total} -> {total + added} settlers; measuring in {SETTLE} s")
                                settle_until = time.time() + SETTLE
                            else:
                                state["limit"] = total   # no ground: stop asking every pass
                                self.note("full", f"no more ground: staying at {total} settlers")
                            save_state(state)
            except SystemExit:
                raise
            except Exception as error:  # the game restarting, a file being rewritten: try again
                self.note("pass", f"error in pass: {error!r}"[:300], every=60)
            time.sleep(max(1, PASS - (time.time() - started)))

    def step_back(self):
        """The last batch was too much for the server: send it home."""
        state = self.state
        batch = state.get("batch") or {}
        keep = batch.get("from", 0)
        log(f"the server is too slow: stepping back to {keep} settlers")
        total = 0
        for g in state["gangs"]:
            if g.get("retired"):
                continue
            if total >= keep:
                retire_gang(g)
            else:
                total += len(g["members"])
        retire_carriers(state)
        save_plans(state)
        return keep


def on_tiles(p, size, tiles):
    x, y = round(p[0] - size / 2), round(p[1] - size / 2)
    return any((x + i, y + j) in tiles for i in range(size) for j in range(size))


def unregister_depot(chest):
    have = json.loads(DEPOTS.read_text(encoding="utf-8"))
    keep = [d for d in have if not (d.get("gang") and tuple(d["chest"]) == tuple(chest))]
    if len(keep) != len(have):
        write_atomic(DEPOTS, json.dumps(keep, ensure_ascii=False, indent=1) + "\n")


def retire_gang(g, hot=()):
    """Everyone of the gang hands in at its chest and leaves. Whoever still carries something
    is taken home by the director (off the roster and idle: it stores in the return chests).
    `hot`: tiles a plan needs now; the furnaces and chests on them are mined and taken along."""
    from . import crew
    status = crew.status()
    doomed = [{"type": "unbuild", "x": f[0], "y": f[1], "name": "stone-furnace"} for f in g["furnaces"] if on_tiles(f, 2, hot)]
    for c in g["chests"]:
        if on_tiles(c, 1, hot):
            unregister_depot(c)
            doomed.append({"type": "unbuild", "x": c[0], "y": c[1], "name": "iron-chest"})
    present = [n for n in g["members"] if n in status]
    for i, name in enumerate(g["members"]):
        if name not in status:
            continue
        cmds = []
        if g["furnaces"]:
            cx, cy = g["centre"]
            cmds.append({"type": "feed", "x": cx, "y": cy, "radius": g["radius"], "entity": "stone-furnace",
                         "item": g["ore"], "give": 50, "max": 50})
            cmds.append({"type": "collect", "x": cx, "y": cy, "radius": g["radius"], "entity": "stone-furnace"})
        for c in g["chests"]:
            cmds.append({"type": "store", "x": c[0], "y": c[1], "skip": True})
        if g.get("feed"):
            cmds = feed_cycle(g, g["stands"][i])[2:]
        if doomed and name == present[-1]:
            cmds += [{"type": "wait", "ticks": 120}] + doomed
        crew.order(name, cmds + [{"type": "leave"}], True)
    g["retired"] = True
    log(f"gang {g['id']} goes home")


def retire_carriers(state, everyone=False):
    from . import crew
    by_id = {g["id"]: g for g in state["gangs"]}
    status = crew.status()
    for name, c in list(state["carriers"].items()):
        served = [by_id[i] for i in c["gangs"] if i in by_id and not by_id[i].get("retired")]
        if served and not everyone:
            c["gangs"] = [g["id"] for g in served]
            continue
        if name in status:
            cmds = []
            for i in c["gangs"]:
                g = by_id.get(i)
                if g:
                    cmds.append({"type": "walk", "x": g["depot_stand"][0], "y": g["depot_stand"][1], "radius": 3})
                    cmds.append({"type": "refuel", "x": g["centre"][0], "y": g["centre"][1], "radius": g["radius"],
                                 "min": 45, "give": 10})
            crew.order(name, cmds + [{"type": "leave"}], True)
        del state["carriers"][name]


# --- commands -----------------------------------------------------------------------------

def parse(argv):
    opts, rest = {}, []
    it = iter(argv)
    for a in it:
        if a in ("--ore", "--patch", "--step-to", "--guards"):
            opts[a] = next(it)
        else:
            rest.append(a)
    kind = opts.get("--ore", "iron")
    if kind not in KINDS:
        raise SystemExit(f"--ore is one of {', '.join(KINDS)}")
    patches = [int(v) for v in opts["--patch"].split(",")] if "--patch" in opts else None
    return rest, kind, patches, int(opts["--step-to"]) if "--step-to" in opts else None, \
        int(opts["--guards"]) if "--guards" in opts else None


def cmd_plan(n, kind, wanted):
    state = load_state()
    ground, patches = ground_for(state)
    gangs = plan_gangs(ground, order_patches(patches, wanted), kind, n)
    spec, num = KINDS[kind], numbers(kind)
    placed = sum(len(g["stands"]) for g in gangs)
    print(f"{kind}: {placed} of {n} settlers in {len(gangs)} gangs")
    for g in gangs:
        far = "" if ground.guarded(*g["centre"], within=GUARD_FAR) else "  FAR from turrets: guards"
        line = (f"  patch {g['patch']:>2}  bank {g['centre'][0]:7.1f},{g['centre'][1]:7.1f}  {len(g['stands'])} settlers  "
                f"{len(g['furnaces'])} furnaces  {g['ore_left']:>7} ore in reach "
                f"({g['ore_left'] / len(g['stands']) / (MINE_PER_S * 3600):.1f} h)")
        if g["furnaces"]:
            stone = side_stand(ground, "stone", g["centre"], 5 * len(g["furnaces"]) + 100)
            coal = side_stand(ground, "coal", g["centre"], 1500)
            line += (f"  stone {math.dist(stone, g['centre']):.0f} tiles" if stone else "  NO STONE") \
                + (f"  coal {math.dist(coal, g['centre']):.0f} tiles" if coal else "  NO COAL")
        line += far + (f"  {g['soft']} on planned ground" if g.get("soft") else "")
        print(line)
    print(f"per settler: {num['ore']} ore/min mined, {num['product']} {spec['product'] or spec['ore']}/min into the chest; "
          f"a gang of {GANG}: {num['furnaces']} stone furnaces ({num['stone']} stone, mined by the founder), "
          f"{num['coal']} coal/min per settler ({num['carriers']} coal carriers per settler; one per {COAL_GANGS} gangs is sent)")
    print(f"{placed} settlers: {placed * num['product']:.0f} {spec['product'] or spec['ore']}/min")
    print("ore left on the patches of this kind:")
    for p in sorted(patches, key=lambda p: -p["amount"]):
        if p["name"] == spec["ore"]:
            print(f"  patch {p['id']:>2}  {p['amount']:>9,}  at {p['cx']:.0f},{p['cy']:.0f}")
    return gangs


def cmd_start(n, kind, wanted, step_to, guard_per=None):
    state = load_state()
    if alive(state.get("pid")):
        os.kill(int(state["pid"]), signal.SIGTERM)
        time.sleep(1.5)
        state = load_state()
    state["targets"][kind] = n
    if wanted:
        state.setdefault("patches", {})[kind] = wanted
    state["step_to"] = step_to
    if guard_per is not None:
        state["guard_per"] = guard_per   # settlers per guard at far sites; 0: no guards
    state["limit"] = None
    state["stop"] = False
    save_state(state)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as out:
        p = subprocess.Popen([sys.executable, "-m", "agent.gang", "supervise"], cwd=ROOT, stdout=subprocess.DEVNULL,
                             stderr=out, stdin=subprocess.DEVNULL, start_new_session=True)
    print(f"supervisor started (pid {p.pid}): {kind} -> {n} settlers; follow {LOG.relative_to(ROOT)}")


def cmd_feed(plan_name, settlers=None, per=2):
    """Settlers for the feeder chests of a smelting array plan (its "feeders" list)."""
    path = PLANS / (plan_name if plan_name.endswith(".json") else plan_name + ".json")
    path = path if path.exists() else ROOT / plan_name
    plan = json.loads(path.read_text(encoding="utf-8"))
    feeders = plan.get("feeders") or []
    if not feeders:
        raise SystemExit(f"{path.name} has no feeders")
    state = load_state()
    was_up = alive(state.get("pid"))
    if was_up:
        os.kill(int(state["pid"]), signal.SIGTERM)
        time.sleep(1.5)
        state = load_state()
    served = {tuple(k["chest"]) for g in state["gangs"] if not g.get("retired") and g.get("feed")
              for d in g["feed"]["drops"].values() for k in [{"chest": d["stops"][0][1][0]}]}
    todo = [f for f in feeders if tuple(f["chest"]) not in served]
    ground, _ = ground_for(state)
    if settlers and todo:
        per = max(per, -(-settlers // len(todo)))
    gangs = plan_feed(ground, todo, settlers or per * len(todo), per)
    from . import crew
    taken = set(crew.status()) | known_names() | {n for g in state["gangs"] for n in g["members"]} \
        | set(state["carriers"]) | set(state["deaths"]) | set(state.get("guards", {}))
    pool = names(sum(len(g["stands"]) for g in gangs), taken)
    for g in gangs:
        g["id"] = state.get("next_id", 1)
        state["next_id"] = g["id"] + 1
        g["members"] = [pool.pop(0) for _ in g["stands"]]
        g["patch"], g["plan"], g["unborn"], g["born"], g["far"] = 0, path.stem, True, time.time(), False
        g["feed"]["plan"] = path.stem
        state["gangs"].append(g)
        walk = "no walk" if g["far_walk"] <= CHEST_REACH else f"{g['far_walk']} tiles to the feeder"
        print(f"feed gang {g['id']}: {len(g['members'])} settlers on {g['ore']} at {g['centre'][0]:.0f},{g['centre'][1]:.0f} ({walk})")
    save_state(state)
    n = sum(len(g["members"]) for g in gangs)
    print(f"{path.stem}: {n} settlers for {len(todo)} feeders ({MINE_PER_S * 60 * 0.95 * n:.0f} ore/min)")
    if gangs or was_up:
        with open(LOG, "a", encoding="utf-8") as out:
            subprocess.Popen([sys.executable, "-m", "agent.gang", "supervise"], cwd=ROOT, stdout=subprocess.DEVNULL,
                             stderr=out, stdin=subprocess.DEVNULL, start_new_session=True)


def cmd_stop():
    state = load_state()
    if alive(state.get("pid")):
        os.kill(int(state["pid"]), signal.SIGTERM)
        time.sleep(1.5)
        state = load_state()
    for g in state["gangs"]:
        if not g.get("retired"):
            retire_gang(g)
    retire_carriers(state, everyone=True)
    state["targets"] = {}
    state["pid"] = None
    state["stop"] = True
    save_state(state)
    save_plans(state)
    print("everyone was sent home; the banks and the depot chests stay")


def rate(history, seconds, column):
    """Change of a history column per minute over the last `seconds`."""
    if len(history) < 2:
        return None
    last = history[-1]
    first = next((h for h in history if h[0] >= last[0] - seconds), history[0])
    if last[0] - first[0] < 20:
        return None
    return (last[column] - first[column]) / (last[0] - first[0]) * 60


def cmd_status(live=True):
    state = load_state()
    gangs = [g for g in state["gangs"] if not g.get("retired")]
    up = alive(state.get("pid"))
    settlers = sum(len(g["members"]) for g in gangs)
    print(f"supervisor {'running' if up else 'NOT RUNNING'}; targets {state['targets']}; limit {state.get('limit')}; "
          f"{settlers} settlers in {len(gangs)} gangs, {len(state['carriers'])} coal carriers, "
          f"{len(state.get('guards', {}))} guards")
    h = state["history"]
    for label, seconds in (("2 min", 120), ("10 min", 600)):
        r = rate(h, seconds, 2)
        if r is not None:
            print(f"smelted by the banks, last {label}: {r:.0f}/min ({r / max(1, settlers):.1f} per settler)")
    if h:
        print(f"in the gangs' depot chests: {h[-1][3]}")
    if live:
        from . import crew
        status = crew.status()
        mine = {n for g in gangs for n in g["members"]} | set(state["carriers"])
        here = [status[n] for n in mine if n in status]
        errors = [(n, status[n]["error"]) for n in mine if n in status and status[n].get("error")]
        carried = sum((w.get("items") or {}).get(i, 0) for w in here if isinstance(w.get("items"), dict)
                      for i in ("iron-plate", "copper-plate", "stone-brick"))
        print(f"in the game: {len(here)} of {len(mine)} present, {len(errors)} stopped on an error, {carried} plates in their hands")
        for n, e in errors[:10]:
            print(f"  {n}: {e}")
        m = measure(10)
        print(f"server: {m['ups']} UPS, RCON round trip {m['rtt']} s, crew status {state.get('rtt')} s")
    for g in gangs:
        print(f"  gang {g['id']:>3} {g['kind']:6} patch {g['patch']:>2} at {g['centre'][0]:6.0f},{g['centre'][1]:6.0f}: "
              f"{len(g['members'])} settlers, furnaces {g.get('built', 0)}/{len(g['furnaces'])}, fuel {g.get('fuel', 0)}, "
              f"made {g.get('made', 0)}, chest {g.get('stock', 0)}, restarts {g.get('restarts', 0)}")
    if state["curve"]:
        print("UPS curve (settlers: before -> after the batch):")
        for p in state["curve"]:
            print(f"  {p['at']}  {p['settlers']:>4} (+{p['carriers']} carriers): {p['before']['ups']} -> {p['after']['ups']} UPS, RCON {p['after']['rtt']} s")
    try:
        _, patches = load_ground()
        print("ore left: " + ", ".join(f"patch {p['id']} {p['name']} {p['amount']:,}" for p in sorted(patches, key=lambda p: p["id"])))
    except Exception as error:
        print(f"ore left: unknown ({error!r})")
    for e in state["errors"][-8:]:
        print(f"  {e['at']} {e['text']}")


def main():
    argv = sys.argv[1:]
    rest, kind, wanted, step_to, guard_per = parse(argv)
    cmd = rest[0] if rest else ""
    if cmd == "plan":
        cmd_plan(int(rest[1]) if len(rest) > 1 else GANG, kind, wanted)
    elif cmd == "start" and len(rest) == 2:
        cmd_start(int(rest[1]), kind, wanted, step_to, guard_per)
    elif cmd == "feed" and len(rest) >= 2:
        cmd_feed(rest[1], int(rest[2]) if len(rest) > 2 else None)
    elif cmd == "supervise":
        Supervisor(load_state()).run()
    elif cmd == "status":
        cmd_status()
    elif cmd == "ups":
        print(json.dumps(measure(int(rest[1]) if len(rest) > 1 else UPS_SECONDS)))
    elif cmd == "stop":
        cmd_stop()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
