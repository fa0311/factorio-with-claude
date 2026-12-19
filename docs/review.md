# Code review, 2026-12-19

Read-only review of the agent modules and Lua, plus an offline test suite (`bin/test`,
`tests/`). No game changes were made. The only RCON-free check run against real data was
`bin/oil check` over every plan plus a few local queries of `runtime/world.db`.

`agent/director.py`, `lua/modules/crew.lua`, `agent/power.py`, `agent/chatter.py`,
`agent/say.py` and the new sentinel files changed while this review ran. Findings are against
the working tree as of 20:15. These were already fixed in the new director and are not
listed below: `crew.threats` searching the whole surface every second (it now searches
`cell_boxes` around the base every 3 s), guard numbering (now max + 1), a queued name with no
plan file blocking the foreman, `build.start` raising SystemExit past the foreman, and
built plans being surveyed again every 20 s (now cached for `STANDS`).

Tests that show a bug still open are marked `@unittest.expectedFailure` with a docstring
pointing here. When a bug gets fixed, its test reports "unexpected success": remove the
decorator then.

## Ranked findings

### 1. The director exits on SystemExit from power.plant_boxes (crash)
`agent/power.py:389` raises `SystemExit` when a cluster of boilers, engines and pumps spans
more than 300 tiles. `director.power()` calls it every 30 s, and `director.main()` only
catches `Exception`, which does not include SystemExit. The director process then ends.
Nothing restarts it: `bin/director` runs bare, outside any loop. Every plan generator that
calls `Plan.save()` with problems raises SystemExit too, and so would any part of the loop
that reaches one. Today's plant measures 62 x 71 tiles, so this only fires once the plant
grows.
Test: `tests/test_director.py Loop.test_system_exit_from_a_part_does_not_end_the_director`.

Patch for `agent/power.py:389`:
```python
-            raise SystemExit(f"plant area {x1},{y1}..{x2},{y2} is too large to search")
+            raise RuntimeError(f"plant area {x1},{y1}..{x2},{y2} is too large to search")
```
The general fix is the next patch.

### 2. One failing part of the director's pass starves all the others (stall)
`director.main()` wraps the whole pass in one `try`. `step()` runs first in every pass. When
it raises, guard, defence, foreman, research, power, camera and database all stop running
until the cause goes away. Causes that persist:
- a hand edit of `config/roster.json` that is not valid JSON. The mtime check retries
  `load_roster()` every second and raises every time.
- a roster entry with no `"spawn"` gives a KeyError at `step()` line 198.
- `crew.status` failing while `bin/crew load` reloads the module. This one is short.

`camera()` runs before `database()`. It raises on every pass while no builder is busy if any
plan has `"entities": []` (`max()` of an empty list, line 362) or is being rewritten
(JSONDecodeError). `world.db` then goes stale, and with it the threat boxes, `power.watch`,
`threat.escalate` and the guard's ground checks.
Test: `Loop.test_a_failing_part_does_not_stop_the_others`.

Patch for `agent/director.py` `main()`:
```python
def part(name, fn, *args):
    try:
        return fn(*args), True
    except (Exception, SystemExit) as error:   # one part failing never stops the others
        log(f"error in {name}: {error!r}"[:400])
        return None, False

def main():
    once = sys.argv[1:] == ["once"]
    building = {}
    roster, stamp = {}, 0
    missing_since, known = {}, set()
    while True:
        try:
            mtime = ROSTER.stat().st_mtime
            if mtime != stamp:
                stamp = mtime                      # a bad edit is reported once, not every second
                roster = load_roster()
                log(f"roster loaded: {len(roster)} workers")
        except (OSError, ValueError) as error:
            log(f"roster: {error}; keeping the last good one")
        result, ok = part("step", step, roster, missing_since, known)
        status, threats = result if ok else ({}, [])
        if ok:   # these need a true picture of the crew
            part("sentinel", watch, status, building)
            part("foreman", foreman, status, building)
            part("camera", camera, status, building)
        part("guard", guard, threats, building)
        part("defence", defence, building)
        part("research", research, building)
        part("power", power, building)
        part("database", database, building)
        if once:
            return
        time.sleep(1 if not known else 2)
```
Patch for `camera()`, where it collects the sights:
```python
            for path in sorted((ROOT / "plans").glob("*.json")):
-                es = json.loads(path.read_text(encoding="utf-8"))["entities"]
+                try:
+                    es = json.loads(path.read_text(encoding="utf-8"))["entities"]
+                except (OSError, ValueError, KeyError):
+                    continue
+                if not es:
+                    continue
 ...
+        if not sights:
+            state.pop("sights", None)
+            state["camera"] = now + 30
+            return
         state["sight"] = (state.get("sight", -1) + 1) % len(sights)
```
`database()` should also close its connection in a `finally`. Today it leaks one connection
per failed sync.

### 3. world.scan grows with the charted map, every 2 minutes, inside the director (freeze risk)
`director.database()` calls `world.scan()` every 120 s. That scans every charted chunk,
one RCON call per chunk column, and returns every tree, rock and ore tile. The radars
(`radar-1`) and the scout keep charting, so the cost grows on its own: a 1500 x 1500 charted
area is about 47 calls of several hundred kB, all synchronous in the loop. The scan already
holds 11,717 entities over an area of 830 x 850 tiles.
`world.LIVE` (every 15 s) and `lua/observe/factory.lua` / `doctor.lua` summary also run
`find_entities_filtered` with no area, which breaks the bounded-search rule.

Patch for `director.database()`: refresh only the ground around the base often, and the
whole map rarely:
```python
    if now >= state.get("db_map", 0):
        state["db_map"] = now + 120
        boxes = threat_boxes(now)
        if boxes and now < state.get("db_full", 0):
            for b in boxes:
                world.scan(tuple(b))
        else:
            state["db_full"] = now + 1800
            world.scan()
```
For `LIVE`, add `area = BASE` from the same boxes, or a fixed `{{-700,-700},{700,700}}`, to
both `find_entities_filtered` calls.

### 4. build.survey replies are hundreds of kB per plan (stream lag)
`build.py:180-193` searches every obstacle and every player-colliding tile in the bounding
box of all of a plan's entities plus 12 tiles. It does this even for entities that already
stand, and the reply carries all of it. Estimates from world.db: factory 270 kB, radar-1
206 kB (its box is 163 x 224 and includes 1,097 water tiles), steel-1 154 kB, brick-1
144 kB. A full pass over the 27 queued plans is about 1.7 MB. The `STANDS` cache now
limits this for finished plans, but every unfinished plan still sends the full reply every
20 s.
Patch: grow the box only from entities that still need work. In the survey Lua:
```lua
-    x1, y1 = math.min(x1, ent.x), math.min(y1, ent.y)
-    x2, y2 = math.max(x2, ent.x), math.max(y2, ent.y)
+    if not r.exists or r.rotate or r.recipe then
+      x1, y1 = math.min(x1, ent.x), math.min(y1, ent.y)
+      x2, y2 = math.max(x2, ent.x), math.max(y2, ent.y)
+    end
```
`stands()` only needs obstacles near the entities in `todo`, so nothing else changes.

### 5. `bin/build scrap` takes down depot chests and anything upgraded (destroys)
`build.scrap` spares only entities whose (name, position) appears in some plan, plus
gun-turret, radar and stone-wall. Fourteen chests listed in `config/depots.json` are in no
plan: the HQ chests, `OLD_DEPOTS` and the early depots at (6.5,-35.5), (12.5,-35.5) and so
on. A scrap over the bus area would mine them and the builders' stock with them. It would
also take down:
- a laser turret,
- anything standing at a planned spot in another tier (an assembling-machine-2 where a plan
  says -1, a fast inserter where it says inserter),
- hand-placed poles that join outposts.

Patch for `agent/build.py` `scrap()`:
```python
-            planned.add((e["item"], round(e["x"] * 2), round(e["y"] * 2)))
+            planned.add((round(e["x"] * 2), round(e["y"] * 2)))     # any tier at a planned spot stays
+    for d in json.loads((ROOT / "config" / "depots.json").read_text()):
+        planned.add((round(d["chest"][0] * 2), round(d["chest"][1] * 2)))
 ...
-    doomed = [e for e in found if (e["name"], round(e["x"] * 2), round(e["y"] * 2)) not in planned
+    doomed = [e for e in found if (round(e["x"] * 2), round(e["y"] * 2)) not in planned
```
Also add to `KEEP`: `"laser-turret", "flamethrower-turret", "rocket-silo", "big-electric-pole",
"medium-electric-pole", "substation"`.

`build.sweep` (`build.py:553`) searches `item-entity` over the whole surface. Give it an
area, for example the base boxes. `scrap` does not check how big the area it is given is;
refuse anything over 512 tiles a side.

### 6. Two plans lay one belt in two directions (ping-pong on every pass)
`bin/oil check` over all 60 plans found only the expected overlaps (oil-advanced over
oil-refinery and oil-chemistry, which it replaces), and see the oil-west note at the end.
The checker and `Plan.add` both treat "same 1x1 item on one tile" as fine without comparing
direction, so they miss this:
**purple-circuits and purple-pack both have a transport-belt at (62,-214) and (62,-226),
facing east in one plan and north in the other.** Once both stand, each foreman pass over
the queue turns that belt to its own direction, back and forth, and one of the two lines
is always broken.
Tests: `PlanAdd.test_two_plans_may_not_lay_one_belt_two_ways` (layout).

Patch for `agent/layout.py`. In `__init__`, next to `self.reserved`:
```python
+        self.reserved_dir = {}
 ...
                         self.reserved[(x + i, y + j)] = (path.stem, e["item"])
+                        self.reserved_dir[(x + i, y + j)] = (e.get("dir", "north"), e.get("ug"))
```
In `add()`:
```python
                 if other == item and w == h == 1:
-                    continue  # two plans lay the same belt or pole: fine
+                    if item not in BELTS or self.reserved_dir.get(c) == (extra.get("dir", "north"), extra.get("ug")):
+                        continue  # two plans lay the same pole, or the same belt the same way: fine
```
In `agent/oil.py` `check()` (line 399):
```python
-                same = ents[m]["item"] == e["item"] and len(footprint(e)) == 1
+                same = (ents[m]["item"] == e["item"] and len(footprint(e)) == 1
+                        and (ents[m].get("dir"), ents[m].get("ug")) == (e.get("dir"), e.get("ug")))
```
Then regenerate one of the two purple plans.

### 7. Plan and config files are written in place, sometimes in two steps (torn reads)
`Plan.save` (`layout.py:401`), `rocket.write`, `defense.save` and `FluidPlan.save`
(`oil.py:706`) all use `write_text`. The last two write the file, then read it and write it
again with the `"defense"` or `"replaces"` key added. `base.write_depots` and the three
queue writers in the director also write in place. Meanwhile other processes read these
files: the foreman (`prepare`, `later_recipes`), every `Plan()` (other plans' ground),
`guard_spot`, `threat.built_fraction` and `director.returns()`. Between the two writes,
`oil-advanced.json` has no `replaces`. If `later_recipes` reads it then, the foreman sets
the old plans' recipes again. `base.factory()` also writes `config/depots.json` before
`p.save()`, so a factory layout that fails with problems still replaces the depot list.

Patch: one helper, used everywhere a shared file is written (for example in `agent/paths.py`):
```python
import os

def write_atomic(path, text):
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")   # not *.json: plans/ is globbed
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
```
Give `Plan.save(self, **meta)` extra top-level keys so `defense.save` and `FluidPlan.save`
write once. Use `write_atomic` for `QUEUE` in the director and for `write_depots`. In
`base.factory()`, call `write_depots` only after the plan has saved without problems.

### 8. build.DEPOTS is read once, at import (new depots unseen until restart)
`build.py:51`. The director imports `build` once, so new or moved depot chests never reach
the foreman's survey and fetch until the director restarts. `assault.py:40` copies the same
list. `director.returns()` reads the file each time, so the two views differ.
Patch for `agent/build.py`:
```python
def load_depots():
    return json.loads((ROOT / "config" / "depots.json").read_text())

DEPOTS = load_depots()
...
def prepare(path, workers=1, partial=False):
+    global DEPOTS
+    DEPOTS = load_depots()
```
Do the same at the start of `repair()`.

### 9. SIZE is incomplete, so other plans' big machines reserve one tile (overlaps)
`layout.SIZE` has no entry for chemical-plant, oil-refinery (5x5), pumpjack, storage-tank,
electric-furnace, rocket-silo (9x9), cargo-landing-pad, offshore-pump or pump. Only
generators that call `oil.register_sizes` get them. Those that do not (base, mining,
smelting, blue, director's `guard_spot` before the first `threat.built_fraction`) reserve a
single tile for those entities and can lay belts or turrets inside them. `bin/oil check`
catches it after the fact. Nothing overlaps today.
Patch for `agent/layout.py` `SIZE`:
```python
+    "chemical-plant": (3, 3), "oil-refinery": (5, 5), "pumpjack": (3, 3), "storage-tank": (3, 3),
+    "electric-furnace": (3, 3), "assembling-machine-3": (3, 3), "rocket-silo": (9, 9),
+    "cargo-landing-pad": (8, 8), "laser-turret": (2, 2), "big-electric-pole": (2, 2),
+    "substation": (2, 2), "accumulator": (2, 2), "solar-panel": (3, 3), "beacon": (3, 3),
```
Even better, have `Plan.__init__` call `oil.register_sizes` for the items of the plan files
it reserves.

### 10. Privacy: the last filter before the stream is the weakest
Every spoken or shown line passes through `say.redact` (`narrator_speech` line 112 calls it
when a line plays). It only removes the literal secret file contents and IPv4 addresses. It
does not remove e-mail addresses, paths, tokens, URLs or IPv6. `chatter.redact` is stronger
but has gaps of its own:
- The stream-key pattern is lower case only.
- A secret file is matched only as a whole. A single value from a multi-line (env or JSON)
  file passes when said alone.
- Only `/home/` and `~/` paths are hidden. `/tmp/claude-1000/<user>/...`, `/root/` and
  `/Users/` are not.
- `SECRETS.glob("*")` does not look into subfolders. A folder there makes `read_text` raise.
  That fails closed: chatter logs the error and stays silent forever.

Chatter also follows the newest `*.jsonl` in the project's session folder. Every agent
session started in this folder writes there, so it may narrate another agent's session
instead of the streamer's.
Tests: `tests/test_privacy.py` (5 expected failures).

Patch: move the patterns into `say.py` and have `chatter.redact` call `say.redact`:
```python
PRIVATE = [
    (re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+"), "***"),
    (re.compile(r"\b[0-9a-z]{4}(-[0-9a-z]{4}){3,}\b", re.I), "***"),            # stream keys
    (re.compile(r"(?:/(?:home|root|tmp|Users|var|etc|opt|mnt|srv)/|~/)[^\s`'\")]*"), "(path)"),
    (re.compile(r"\b[A-Za-z0-9_\-]{32,}\b"), "***"),                            # tokens
    (re.compile(r"https?://\S+"), "(link)"),
    (re.compile(r"\b\d{1,3}(\.\d{1,3}){3}\b"), "***"),
    (re.compile(r"\b(?:[0-9a-f]{1,4}:){3,7}[0-9a-f]{1,4}\b", re.I), "***"),      # IPv6
]

def _secrets():
    found = set()
    for path in SECRETS.rglob("*"):
        if not path.is_file():
            continue
        text = path.read_text(errors="replace").strip()
        found.add(text)
        for line in text.splitlines():
            line = line.strip()
            found.add(line)
            for sep in ("=", ":"):
                if sep in line:
                    found.add(line.split(sep, 1)[1].strip().strip("\"',"))
    return sorted((s for s in found if len(s) >= 6), key=len, reverse=True)

def redact(message):
    for secret in _secrets():
        message = message.replace(secret, "***")
    for pattern, to in PRIVATE:
        message = pattern.sub(to, message)
    return message
```
For the transcript, pin chatter to one session: pass its id via `bin/chatter SESSION` or an
environment variable, instead of following the newest file.

### 11. Defence puts a plan ahead of the plan it depends on (wrong order)
**Fixed 2026-12-19** in `director.defence()` (the plan goes right behind its `after` plans); the test is no longer an expected failure.
`threat.escalate` counts a queued `after` plan as done (`missing = [... not stands(m) and m
not in queue]`). `director.defence()` then inserts the new plan at index 0, in front of
the plan it hangs off. For example, defense-2-factory would be built before defense-1-ne's
ammo line.
Test: `Defence.test_a_plan_does_not_jump_ahead_of_the_plan_it_needs`.
Patch for `director.defence()`:
```python
-        queue.insert(0, step["plan"])
+        from . import defense
+        after = defense.meta_of(step["plan"]).get("after", [])
+        queue.insert(max([queue.index(a) + 1 for a in after if a in queue], default=0), step["plan"])
```

### 12. The belt router can dive over an underground of the same axis (miswired belts)
`Plan.route` only asks whether the exit tile is free. Tiles under the dive are not checked.
When one of them holds a standing or planned underground belt on the same axis, the game
pairs our entrance with that belt instead.
Test: `Router.test_does_not_dive_over_an_underground_of_the_same_axis`.
Patch for `layout.py` `route()`, in the dive loop:
```python
                     for gap in range(1, reach + 1):
+                        t = (x + dx * gap, y + dy * gap)
+                        if (self.world.solid.get(t) == "underground-belt"
+                                or self.reserved.get(t, ("", ""))[1] == "underground-belt"
+                                or (t in self.tiles and self.entities[self.tiles[t]]["item"] == "underground-belt"
+                                    and self.entities[self.tiles[t]]["dir"] in (d, OPPOSITE[d]))):
+                            break   # an underground of ours below would steal the pairing
                         to = (x + dx * (gap + 1), y + dy * (gap + 1))
```
`World` does not keep directions, so a standing underground blocks either way, which is the
safe choice. Smaller issue: `route(a, a)` gives a belt with `"dir": None`.

### 13. Smaller items
Director items **fixed 2026-12-19**: rostered jobs restart with a 30 s backoff (`RESTART_DELAY`), `cell_boxes` logs dropped boxes, and `director.defence()` passes `techplan.QUEUE_SIZE` to `threat.queue_research`. The Lua items and `Plan.wire` are open.
- `crew.lua` `M.status` (line 752) reads `w.entity.get_main_inventory()` without a
  `w.entity.valid` check. A worker killed between `on_tick` and the RCON call makes status
  raise, which costs a whole director pass (see 2). Patch:
  `for name, w in pairs(state().workers) do if w.entity.valid then ... end end`.
- `crew.lua` craft errors (`craft_on`, line 113) set `w.error` but leave the queue. A
  rostered job that cannot craft (log: "あやめ stopped (craft: cannot craft
  firearm-magazine)", 28 times) is restarted every second with no backoff. Give
  `step()` a per-worker `next_restart = now + 30`.
- `sentinel.lua` subscribes to `on_entity_damaged` with no event filter. The handler runs
  for every bullet that hits a biter. It returns early, but during big fights that is
  thousands of Lua calls a second. If `boot.lua` can pass filters, use
  `{{filter = "type", type = "unit", invert = true}}`.
- `director.cell_boxes(limit=60)` drops boxes beyond 60 without a word, so parts of a large
  base would never be searched for enemies. Log it, or merge boxes.
- `assault.lua` `on_tick`: with no target, `find_nearest_enemy` runs every tick per worker
  (`not (t and t.valid)`). Cache "nothing found" for 10 ticks.
- `threat.queue_research` trims the research queue to 7, and techplan fills it to 7. They
  agree today. Keep the two numbers the same constant.
- The `Plan.wire` search area is about 400 tiles of Manhattan distance with no heuristic,
  so a wire with no route can take minutes. This only affects generators, not the live
  loop.

## Plan-vs-plan check (`bin/oil check` over all 60 plans)
- Overlaps: 113 tiles, all of them oil-advanced over oil-refinery (50) and oil-chemistry
  (63), which it `replaces`. Expected.
- Hidden by the checker: the purple-circuits / purple-pack belt direction conflict (finding 6).
- `pipe-to-ground at (52,-129) / (62,-129)` (oil-west's crude, running east-west) "dives
  into" oil-advanced's water pipe-to-ground at (60,-129), which faces south. A
  perpendicular pipe-to-ground should not pair, so this is probably a false positive of
  the checker. Confirm with `bin/build check plans/oil-west.json --partial` before
  building.
- Six oil-west pumpjacks report "crude output goes nowhere". The crude goes through a pump
  at (-85,-155), and the checker probably does not join networks through pumps. Unverified.

## Tests (`bin/test`, 103 tests, about 0.2 s, offline)
- `tests/fakes.py`: `FakeWorld` (a `World` built from dicts with an in-memory database) and
  `Sandbox` (a temporary plans/ and config/; patches `layout.PLANS` and `layout.World`).
- `tests/test_layout.py`: Plan.add (free ground, overlaps, existing, water/trees, optional,
  replace, reserved, `reserve=`, shared poles, own last version, `adopt`, save), the router
  (straight, turns and `last`, dive under a wall, reach, no exit on the goal, dive_first,
  blocked ends, avoid), poles and wire (one network, stepping back, around a wall, reuse),
  Bus geometry for depot start/tail/end (no problems, no overlap, every machine and
  inserter powered, one pole network, every inserter between a belt/machine/chest pair,
  depot chests fed and their stands free and in reach, lanes 3 apart).
- `tests/test_build.py`: Kit (taking from depots, finished items first, two belts per
  craft, rollback on a shortage, unresearched recipes, `put`), the crafting order, and
  `arrange`/`orders` (take, then craft, then place; ingredients first; reach; partial cut;
  stand spots off footprints; split; tour).
- `tests/test_threat.py`: escalate (polluted nest, quiet, already queued, built plans
  skipped, `after` notes, stock shortage, drops, assault, research by evolution), and
  analyse.
- `tests/test_director.py`: power, defence and guard queue edits on a temporary queue
  file; the foreman (skips built plans, stands cache, waits for builders, a broken or
  missing plan does not block, start refusing); `cell_boxes`; the loop with `once`.
- `tests/test_privacy.py`: chatter.redact and say.redact with made-up secrets.

Not covered: sentinel.py, quartermaster.py and streamfacts.py (they appeared during the
review), Lua code (no Lua runtime offline), and the oil/power/rocket stage generators.
