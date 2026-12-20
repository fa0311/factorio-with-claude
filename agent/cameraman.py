"""The stream's director of photography: decides what the camera shows, from live signals.

The director calls shoot(status, state, threats) every loop; it reuses what the director already
has (the crew status and the enemy sightings) plus a few cheap local reads (plans/, the world
database, the narrator's facts file, the assault log's size). The game calls are the camera
move itself (lua/modules/camera.lua, which eases every move) and camera.sight (what is visible).

Each loop every possible subject gets a score; the camera stays on its subject at least
MIN_CUT seconds (and the subject's own hold time unless something clearly better comes up),
then cuts to the best one. A moving subject is followed with gentle glides, which are not cuts.

  subject                                  score   hold
  bin/look (Claude points the camera)      always  until it ends
  a fight at our buildings / alerts.json   100+    20 s
  the assault team fighting                90      20 s
  a plan just finished (slow flyover)      70      its length
  a plan rebuilt / extended                60      12 s
  the aftermath of a fight                 45      12 s (a minute after it)
  damage alerts (runtime/alerts.json)      50-95   15 s
  the rescue pair repairing                65      15 s
  a machine row that just started working  55      12 s
  the busiest construction site            40+4/builder  15 s
  the assault team or a scout far away     35-50   15 s
  a tour of the factory                    10      14 s

What is on screen goes to runtime/camera-subject.json; the narrator shows it on the HUD.

Only live ground is shown. In remote view a chunk out of radar range shows the map's old picture
and an uncharted one is black, so every cut, glide and flyover step goes through frame(): the
view rectangle at its zoom must lie mostly on visible chunks (Sight, one bounded call to
camera.sight per 4x4-chunk cell, cached SIGHT_TTL s). Otherwise the camera zooms in, slides up to
SHIFT tiles toward the nearest visible ground (the subject stays on screen), or drops the subject
for BLIND seconds and takes the next one. bin/look does the same and warns.

  python -m agent.cameraman --dry [SEC]   print what it would show, every few seconds (moves nothing)
  python -m agent.cameraman test          offline checks
"""
import json
import math
import re
import sqlite3
import sys
import time

from . import narrator_words as words
from .paths import ROOT, RUNTIME

STREAMER = "Claude"
HOLD = RUNTIME / "camera.json"            # bin/look
SUBJECT = RUNTIME / "camera-subject.json"
ALERTS = RUNTIME / "alerts.json"
FACTS = RUNTIME / "narrator-facts.json"
ASSAULT_LOG = RUNTIME / "logs" / "assault.log"
DB = RUNTIME / "world.db"
PLANS = ROOT / "plans"

MIN_CUT = 6.0        # never cut sooner than this
EVERY = 2.0          # seconds between two looks at the signals
LINGER = 10          # seconds a subject may vanish before the camera gives up on it
FOLLOW = 12          # tiles a subject must move before the camera follows it
BASE = (0.0, -60.0)
FAR = 130            # tiles from the base where a party counts as "far away"
LOOK_TIMEOUT = 3     # seconds a camera call may take: a stalled server must not hold the director
BLIND = 30           # seconds a subject on unseen ground is left out
TRIES = 4            # subjects tried per decision before the camera stays where it is
from .build import NAMES as BUILDERS  # noqa: E402  the foreman's builders
RESCUE = ["まもり", "たすけ"]  # agent/sentinel.py
ASSAULT = ["たける", "はやと", "りく", "げん"] + [f"隊員{i}" for i in range(1, 21)]  # agent/assault.py


def zoom_for(width, height):
    """The zoom that fits a subject of this many tiles on a 1920x1080 screen, with a margin.
    At zoom 1 the screen shows 60 x 34 tiles."""
    z = min(60 / (width + 12), 33.75 / (height + 8))
    return round(max(0.3, min(0.7, z)), 2)


NEST_HOME = 48   # tiles: 1.5 chunks, a nest's own ground (where its biters stand idle)


def _nests():
    """Known nest centres (runtime/threat-nests.json, written by bin/threat)."""
    try:
        return [(n["x"], n["y"]) for n in json.loads((RUNTIME / "threat-nests.json").read_text())]
    except (OSError, ValueError, KeyError, TypeError):
        return []


# --- what the stream can see -------------------------------------------------------------

SIGHT_R = 6          # chunks around a cell's centre read by one camera.sight call (13 x 13)
SIGHT_CELL = 4       # chunks a side of the cells the reads are cached by
SIGHT_TTL = 10       # seconds a read stays good (radar coverage changes slowly)
VIS_MIN = 0.75       # share of the view that must be on visible (live) chunks
CHART_MIN = 0.97     # share of the view that must be charted (not black)
ZOOM_MAX = 1.0       # the closest the camera zooms in to fit visible ground
SHIFT = 48           # tiles the camera may slide off its subject toward visible ground
READS = 2            # camera.sight reads one camera decision may make (cache misses)


def view(x, y, zoom):
    """The tiles a 1920x1080 screen shows at this zoom: (x1, y1, x2, y2)."""
    hw, hh = 30 / zoom, 16.875 / zoom
    return x - hw, y - hh, x + hw, y + hh


class Sight:
    """Which chunks the streamer's force sees, read around the asked point and cached.
    state(cx, cy): 0 uncharted, 1 charted but out of sight, 2 visible, None unknown (no answer)."""

    def __init__(self, query=None, now=time.time):
        self.query = query or _sight_query
        self.clock = now
        self.grids = {}      # cell -> (time, cx0, cy0, r, digits or None)
        self.calls = 0
        self.budget = None   # reads still allowed in this decision (None: no limit)
        self.short = False   # a read was refused for the budget (the answer is "later")

    def _grid(self, cx, cy):
        now = self.clock()
        cell = (cx // SIGHT_CELL, cy // SIGHT_CELL)
        for key, (t, x0, y0, r, digits) in self.grids.items():
            if digits is None:  # no answer: only its own cell waits, and not long
                if key == cell and now - t < SIGHT_TTL / 2:
                    return x0, y0, r, digits
            elif now - t < SIGHT_TTL and abs(cx - x0) <= r and abs(cy - y0) <= r:
                return x0, y0, r, digits
        x0, y0 = cell[0] * SIGHT_CELL + SIGHT_CELL // 2, cell[1] * SIGHT_CELL + SIGHT_CELL // 2
        if self.budget is not None and self.budget <= 0:
            self.short = True
            return x0, y0, SIGHT_R, None  # unknown: this decision has read enough
        self.calls += 1
        try:
            digits = self.query(x0, y0, SIGHT_R)
        except Exception:
            digits = None
        if digits is not None and len(digits) != (2 * SIGHT_R + 1) ** 2:
            digits = None
        if self.budget is not None:
            # A stalled server (no answer) is not asked again in this decision.
            self.budget = self.budget - 1 if digits is not None else 0
        self.grids = {k: v for k, v in self.grids.items() if now - v[0] < SIGHT_TTL}
        # An unanswered read is kept a little too: a stalled server is not asked every loop.
        self.grids[cell] = (now, x0, y0, SIGHT_R, digits)
        return x0, y0, SIGHT_R, digits

    def state(self, cx, cy):
        x0, y0, r, digits = self._grid(cx, cy)
        if digits is None:
            return None
        return int(digits[(cy - y0 + r) * (2 * r + 1) + (cx - x0 + r)])

    def cover(self, x1, y1, x2, y2):
        """(visible share, charted share) of a box, by area; None when the game did not answer."""
        vis = chart = total = 0.0
        for cx in range(math.floor(x1 / 32), math.floor((x2 - 1e-6) / 32) + 1):
            w = min(x2, cx * 32 + 32) - max(x1, cx * 32)
            for cy in range(math.floor(y1 / 32), math.floor((y2 - 1e-6) / 32) + 1):
                a = w * (min(y2, cy * 32 + 32) - max(y1, cy * 32))
                st = self.state(cx, cy)
                if st is None:
                    return None
                total += a
                vis += a if st == 2 else 0
                chart += a if st >= 1 else 0
        return (vis / total, chart / total) if total else (0.0, 0.0)

    def good(self, x, y, zoom):
        """The view at (x, y, zoom) shows live ground (None: unknown)."""
        here = self.state(math.floor(x / 32), math.floor(y / 32))
        if here is None:
            return None
        if here != 2:
            return False
        c = self.cover(*view(x, y, zoom))
        if c is None:
            return None
        return c[0] >= VIS_MIN and c[1] >= CHART_MIN

    def frame(self, x, y, zoom, subject=None):
        """The view to use for a look at (x, y, zoom): (x, y, zoom, note) or None when no view
        near it shows live ground. `subject` (x, y) must stay on screen (default the point).
        note: "" as asked, "zoom" zoomed in, "shift" slid toward visible ground, "unknown" the
        game did not answer (the look goes ahead as asked), "later" this decision may read no
        more (the caller waits for the next one)."""
        sx, sy = subject or (x, y)
        self.short = False
        zooms = [zoom] + [z for z in (round(zoom * 1.3, 2), round(zoom * 1.7, 2), ZOOM_MAX) if zoom < z <= ZOOM_MAX]
        ok = self.good(x, y, zoom)
        if ok is None:
            return x, y, zoom, "later" if self.short else "unknown"
        if ok:
            return x, y, zoom, ""
        if self.state(math.floor(x / 32), math.floor(y / 32)) == 2:
            for z in zooms[1:]:
                if self.good(x, y, z):
                    return x, y, z, "zoom"
        # Slide toward live ground, as far as keeps the subject on screen (and SHIFT at most):
        # eight directions, half and full way, the nearest view that fits wins.
        tried = []
        for z in zooms:
            hw, hh = min(SHIFT, 30 / z - 6), min(SHIFT, 16.875 / z - 4)
            for ux, uy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                for k in (0.5, 1.0):
                    px, py = sx + ux * hw * k, sy + uy * hh * k
                    d = math.dist((px, py), (x, y))
                    if 0 < d <= SHIFT:
                        tried.append((d, -z, px, py, z))
        for _, _, px, py, z in sorted(tried):
            if self.good(px, py, z):
                return round(px, 1), round(py, 1), z, "shift"
        if self.short:
            return x, y, zoom, "later"
        return None


_sight_missing = [0.0]   # until when the loaded camera module counts as lacking sight


def _sight_query(cx, cy, r):
    """camera.sight for the streamer: digits, or None. Until the game has the new module
    (bin/crew load camera) the function alone goes inline (about 600 bytes, read from
    lua/modules/camera.lua), retried in the module every 5 minutes."""
    from . import rcon
    from .crew import _lua_value
    name = _lua_value(STREAMER)
    out = ""
    if time.time() >= _sight_missing[0]:
        out = rcon.lua(f'rcon.print(remote.call("claude", "call", "camera", "sight", {name}, {cx}, {cy}, {r}))',
                       timeout=LOOK_TIMEOUT).strip()
        if not out.startswith("ok"):
            _sight_missing[0] = time.time() + 300
    if not out.startswith("ok"):
        out = rcon.lua(f"local M = {{}}\n{_sight_source()}\nrcon.print(M.sight({name}, {cx}, {cy}, {r}))",
                       timeout=LOOK_TIMEOUT).strip()
    return out[3:].strip() if out.startswith("ok") else None


def _sight_source():
    """M.sight's text in lua/modules/camera.lua (from its first line to the first unindented end)."""
    text = (ROOT / "lua" / "modules" / "camera.lua").read_text(encoding="utf-8")
    start = text.index("M.sight = function")
    return text[start:text.index("\nend\n", start) + 4]


_sight = None


def fit(x, y, zoom, subject=None):
    """frame() with this process's own Sight (for bin/look and the narrator's hints)."""
    global _sight
    _sight = _sight or Sight()
    return _sight.frame(x, y, zoom, subject)


class Shot:
    def __init__(self, kind, key, label, x, y, w=30, h=20, score=10, hold=14, path=None):
        self.kind, self.key, self.label = kind, key, label
        self.x, self.y, self.w, self.h = x, y, w, h
        self.score, self.hold, self.path = score, hold, path

    def __repr__(self):
        return f"<{self.kind} {self.label} ({self.x:.0f},{self.y:.0f}) {self.score}>"


def where(x, y):
    from .streamfacts import where as w
    return w(x, y)


def _spread(points):
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return (sum(xs) / len(xs), sum(ys) / len(ys), max(xs) - min(xs), max(ys) - min(ys))


def cluster(points, reach=30):
    """The biggest group of points within `reach` (Manhattan) of one of them."""
    best = []
    for p in points:
        group = [q for q in points if abs(q[0] - p[0]) + abs(q[1] - p[1]) < reach]
        if len(group) > len(best):
            best = group
    return best


class Plans:
    """The plans' core boxes (10th to 90th percentile of their entities), re-read when changed."""

    def __init__(self):
        self.boxes, self.stamp = {}, None

    def refresh(self):
        try:
            stamp = max((p.stat().st_mtime for p in PLANS.glob("*.json")), default=0), len(list(PLANS.glob("*.json")))
        except OSError:
            return self.boxes
        if stamp == self.stamp:
            return self.boxes
        self.stamp, boxes = stamp, {}
        for path in PLANS.glob("*.json"):
            try:
                es = json.loads(path.read_text(encoding="utf-8"))["entities"]
            except (OSError, ValueError, KeyError):
                continue
            if not es:
                continue
            xs, ys = sorted(e["x"] for e in es), sorted(e["y"] for e in es)
            lo, hi = len(xs) // 10, max(0, len(xs) - 1 - len(xs) // 10)
            boxes[path.stem] = (xs[lo], ys[lo], xs[hi], ys[hi], len(es))
        self.boxes = boxes
        return boxes

    def at(self, x, y):
        """The smallest plan whose core box holds the point (None)."""
        inside = [(max(1, (b[2] - b[0]) * (b[3] - b[1])), n) for n, b in self.boxes.items()
                  if b[0] - 4 <= x <= b[2] + 4 and b[1] - 4 <= y <= b[3] + 4]
        return min(inside)[1] if inside else None


class Cameraman:
    def __init__(self, move=None, now=time.time, sight=None):
        self.move = move or _look
        self.clock = now
        self.plans = Plans()
        self.subject, self.since, self.aim, self.last_move = None, 0.0, None, 0.0
        self.path_at = 0
        self.flown = {}          # plan -> when its flyover ran
        self.fights = []         # (time, x, y): places where we fought lately
        self.rows = {}           # plan -> working machines at the last count
        self.started = []        # (time, plan): rows that just started working
        self.rows_at = 0.0
        self.tour, self.tour_at = [], -1
        self.last_eval = 0.0
        self.missing = None      # since when the current subject has not been seen
        self.written = (None, 0.0)
        self.sight = sight or Sight(now=now)
        self.blind = {}          # shot key -> until when it is left out (its ground is not seen live)

    # --- signals ------------------------------------------------------------------------

    def candidates(self, status, threats, now):
        shots = []
        boxes = self.plans.refresh()

        # Fights at our buildings (the director's sightings) and alerts from other tools.
        nests = _nests()
        for t in threats or []:
            # Biters standing at their own nest are not a fight: only enemies away from every
            # nest (on their way to us, or at our buildings) are.
            if any(math.dist((t["x"], t["y"]), n) < NEST_HOME for n in nests):
                continue
            self.fights.append((now, t["x"], t["y"]))
            shots.append(Shot("fight", f"fight:{t['x'] // 32},{t['y'] // 32}", f"戦闘中: {where(t['x'], t['y'])}",
                              t["x"], t["y"], 60, 34, 100 + t.get("count", 1), 20))
        for a in _alerts(now):
            kind = "fight" if a["score"] >= 85 else "damage"
            shots.append(Shot(kind, f"alert:{a['kind']}:{a['x'] // 32},{a['y'] // 32}", a["label"],
                              a["x"], a["y"], 60, 34, a["score"], 15))
        self.fights = [f for f in self.fights if now - f[0] < 90]
        if not threats and self.fights:
            _, x, y = self.fights[-1]
            shots.append(Shot("aftermath", f"after:{x // 32},{y // 32}", f"戦いのあと: {where(x, y)}", x, y, 40, 24, 45, 12))

        # The assault team.
        party = [(w["x"], w["y"]) for n, w in status.items() if n in ASSAULT]
        if party:
            x, y, w, h = _spread(cluster(party, 60))
            fighting = _fighting(now)
            far = math.dist((x, y), BASE) > FAR
            if fighting or far:
                shots.append(Shot("assault", "assault", "巣の攻略中" if fighting else f"攻略部隊が移動中: {where(x, y)}",
                                  x, y, w + 30, h + 20, 90 if fighting else 50, 20 if fighting else 15))

        # A scout or anyone else far from the base (not the builders, not the streamer).
        for n, w in status.items():
            if n in ASSAULT or n in BUILDERS or n in RESCUE or n == STREAMER:
                continue
            if math.dist((w["x"], w["y"]), BASE) > FAR + 70 and w.get("doing"):
                shots.append(Shot("scout", f"scout:{n}", f"偵察中: {where(w['x'], w['y'])}", w["x"], w["y"], 30, 20, 35, 15))

        # The rapid-response pair (agent/sentinel.py) rebuilding what was just destroyed.
        rescue = [(w["x"], w["y"]) for n, w in status.items() if n in RESCUE and w.get("doing") not in (None, "walk")]
        if rescue:
            x, y, w, h = _spread(cluster(rescue, 40))
            shots.append(Shot("repair", "repair", f"修理中: {where(x, y)}", x, y, w + 30, h + 20, 65, 15))

        # Construction: the biggest group of builders at work.
        crewed = [(w["x"], w["y"]) for n, w in status.items() if n in BUILDERS and w.get("doing")]
        if crewed:
            group = cluster(crewed)
            x, y, w, h = _spread(group)
            plan = _active_plan(boxes, x, y) or self.plans.at(x, y)
            label = f"建設中: {words.plan_name(plan)}" if plan else f"建設中: {where(x, y)}"
            shots.append(Shot("build", f"build:{plan or round(x / 64)}", label, x, y, w + 24, h + 16, 40 + 4 * len(group), 15))

        # Plans that were just finished, extended or rebuilt (the narrator counts them).
        for name, (kind, at) in _news(now).items():
            if name not in boxes or self.flown.get(name, 0) >= at:
                continue
            x1, y1, x2, y2, _ = boxes[name]
            label = f"{'完成' if kind == 'plan_done' else '建て直し' if kind == 'plan_repaired' else '増設'}: {words.plan_name(name)}"
            if kind == "plan_done":
                shots.append(Shot("finished", f"done:{name}", label, (x1 + x2) / 2, (y1 + y2) / 2, x2 - x1, y2 - y1,
                                  70, 0, path=flyover(x1, y1, x2, y2)))
            else:
                shots.append(Shot("finished", f"done:{name}", label, (x1 + x2) / 2, (y1 + y2) / 2,
                                  min(90, x2 - x1), min(50, y2 - y1), 60, 12))

        # A machine row that just started working.
        if now - self.rows_at > 30:
            self.rows_at = now
            self._count_rows(boxes, now)
        self.started = [s for s in self.started if now - s[0] < 90]
        for at, name in self.started:
            x1, y1, x2, y2, _ = boxes.get(name, (0, 0, 0, 0, 0))
            if x2 > x1:
                shots.append(Shot("started", f"started:{name}", f"動き出した: {words.plan_name(name)}",
                                  (x1 + x2) / 2, (y1 + y2) / 2, min(90, x2 - x1), min(50, y2 - y1), 55, 12))

        # Otherwise a tour.
        shots.append(self._tour_stop(boxes, now))
        return shots

    def _count_rows(self, boxes, now):
        """Working machines per plan from the world database (the director syncs it every 15 s)."""
        try:
            db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=1)
            rows = db.execute("select x, y from machine where status = 'working' and type in "
                              "('assembling-machine', 'furnace', 'lab', 'mining-drill', 'rocket-silo')").fetchall()
            db.close()
        except sqlite3.Error:
            return
        counts = {}
        for x, y in rows:
            name = self.plans.at(x, y)
            if name:
                counts[name] = counts.get(name, 0) + 1
        if self.rows:  # the first count is the baseline
            for name, n in counts.items():
                if n >= 3 and self.rows.get(name, 0) < 2:
                    self.started.append((now, name))
        self.rows = counts

    def _tour_stop(self, boxes, now):
        """The factory piece by piece: plans that have working machines, screens of ~70 tiles."""
        cur = self.subject
        if cur and cur.kind == "tour" and now - self.since < cur.hold:
            return cur  # this stop is not over yet
        if not self.tour:
            stops = []
            for name in sorted(boxes):
                if self.rows and not self.rows.get(name):
                    continue  # nothing works there (yet): nothing to see
                x1, y1, x2, y2, _ = boxes[name]
                cols, rows = max(1, round((x2 - x1) / 90)), max(1, round((y2 - y1) / 50))
                for i in range(cols):
                    for j in range(rows):
                        stops.append((name, x1 + (x2 - x1) * (i + 0.5) / cols, y1 + (y2 - y1) * (j + 0.5) / rows))
            self.tour = stops or [("factory", 0.0, -80.0)]
        name, x, y = self.tour[(self.tour_at + 1) % len(self.tour)]
        return Shot("tour", f"tour:{self.tour_at + 1}", f"見回り: {words.plan_name(name)}", x, y, 75, 42, 10, 14)

    # --- the decision ---------------------------------------------------------------------

    def choose(self, shots, now):
        """The shot to show now: (shot, cut) where cut tells whether the subject changes."""
        best = max(shots, key=lambda s: s.score)
        cur = self.subject
        if cur is None:
            return best, True
        held = now - self.since
        same = next((s for s in shots if s.key == cur.key), None)
        if same is None and cur.kind in ("fight", "build", "assault", "scout"):
            # The same fight or site, drifted into the next cell: follow it rather than cut.
            near = [s for s in shots if s.kind == cur.kind and math.dist((s.x, s.y), (cur.x, cur.y)) < 50]
            if near:
                same = max(near, key=lambda s: s.score)
                same.key = cur.key
        if held < MIN_CUT:
            return same or cur, False
        hold = cur.path[-1][0] + 2 if cur.path else cur.hold
        if cur.path and held < hold:  # a flyover runs to its end, unless a fight breaks out
            return (best, True) if best.score >= 100 else (cur, False)
        if same is None:  # the subject is gone: the fight is over, the builders went home
            self.missing = self.missing or now
            if now - self.missing < LINGER and best.score < cur.score + 30:
                return cur, False  # a builder between two orders, a biter behind a tree: wait a moment
            return best, True
        self.missing = None
        if best.key == cur.key:
            return same, False
        if held < hold:
            return (best, True) if best.score >= cur.score + 30 else (same, False)
        if best.score > same.score or cur.kind == "tour":
            return best, True
        return same, False  # still the best thing to watch

    def shoot(self, status, threats=None):
        now = self.clock()
        if now - self.last_eval < EVERY and not self._path_due(now):
            return
        self.last_eval = now
        hold = _manual(now)
        if hold:
            self.subject = None
            self._write(hold.get("label") or "Claudeが選んだ場所", "manual", hold.get("x", 0), hold.get("y", 0), now)
            return
        if self.subject and self.subject.path and self._path_due(now):
            self.sight.budget = READS
            self._path_step(now)
            return
        self.sight.budget = READS
        shots = [s for s in self.candidates(status or {}, threats or [], now) if self.blind.get(s.key, 0) <= now]
        if self.subject and self.blind.get(self.subject.key, 0) > now:
            self.subject = None  # its ground went out of sight: cut to the next subject
        for _ in range(TRIES):
            if not shots:
                break
            shot, cut = self.choose(shots, now)
            took = self._take(shot, cut, now)
            if took or took is None:  # shown, or no more reads now: the next loop goes on
                break
            # Nothing near it can be seen live: leave it out for a while and take the next one.
            self.blind[shot.key] = now + BLIND
            self.blind = {k: t for k, t in self.blind.items() if t > now}
            shots = [s for s in shots if s.key != shot.key]
            if self.subject is not None and self.subject.key == shot.key:
                self.subject = None
            if shot.kind == "tour":
                self.tour_at += 1  # skip this stop
                shots.append(self._tour_stop(self.plans.boxes, now))
        if self.subject is None:
            # Everything is out of sight (or tried): the base, which radars always cover.
            home = Shot("tour", "home", "見回り: 拠点", BASE[0], BASE[1], 75, 42, 10, 14)
            self.subject, self.since, self.path_at, self.missing = home, now, 0, None
            self._point(home.x, home.y, zoom_for(home.w, home.h), 150 if self.aim else 60, now, check=False)
        self._write(self.subject.label, self.subject.kind, self.subject.x, self.subject.y, now)

    def _take(self, shot, cut, now):
        """Show the chosen shot (cut or follow). False when its ground cannot be seen live,
        None when that is not known yet (no more reads in this decision)."""
        if cut:
            if shot.path:
                prev = self.subject, self.since, self.path_at, self.missing
                self.subject, self.since, self.path_at, self.missing = shot, now, 0, None
                took = self._path_step(now)
                if not took:
                    self.subject, self.since, self.path_at, self.missing = prev
                    return took
                self.flown[shot.key[5:]] = now
            else:
                took = self._point(shot.x, shot.y, zoom_for(shot.w, shot.h), 150 if self.aim else 60, now)
                if not took:
                    return took
                self.subject, self.since, self.path_at, self.missing = shot, now, 0, None
            if shot.kind == "tour":
                self.tour_at += 1
                if self.tour_at % max(1, len(self.tour)) == 0:
                    self.tour = []  # a round is over: look again at what works
            return True
        if shot is not self.subject and shot.key == self.subject.key:
            shot.path, shot.hold = self.subject.path, self.subject.hold
            self.subject = shot  # fresh numbers for the same subject
        if not shot.path and self.aim and math.dist((shot.x, shot.y), self.aim) > FOLLOW and now - self.last_move >= MIN_CUT:
            return self._point(shot.x, shot.y, zoom_for(shot.w, shot.h), 180, now)
        return True

    def _path_due(self, now):
        s = self.subject
        return bool(s and s.path and self.path_at < len(s.path) and now - self.since >= s.path[self.path_at][0])

    def _path_step(self, now):
        """The next leg of a flyover. A leg over unseen ground ends the flyover."""
        _, x, y, zoom, glide = self.subject.path[self.path_at]
        self.path_at += 1
        took = self._point(x, y, zoom, glide, now)
        if took:
            return True
        if took is None:
            self.path_at -= 1  # the same leg on the next loop
            return None
        self.blind[self.subject.key] = now + BLIND
        self.subject.path = None  # held where it is; the next decision cuts away
        return False

    def _point(self, x, y, zoom, glide, now, check=True):
        """Move the camera, framed on live ground. False (no move) when nothing near shows,
        None (no move) when this decision may read no more."""
        if check:
            framed = self.sight.frame(x, y, zoom)
            if framed is None:
                return False
            if framed[3] == "later":
                return None
            x, y, zoom, _ = framed
        self.aim, self.last_move = (x, y), now
        try:
            self.move(round(x, 1), round(y, 1), zoom, glide)
        except Exception:
            pass  # the server is busy; the next loop tries again
        return True

    def _write(self, label, kind, x, y, now):
        if self.written[0] == label and now - self.written[1] < 30:
            return
        self.written = (label, now)
        try:
            from .say import redact
            label = redact(label)
            tmp = SUBJECT.with_suffix(".tmp")
            tmp.write_text(json.dumps({"label": label, "kind": kind, "x": round(x), "y": round(y), "time": now},
                                      ensure_ascii=False), encoding="utf-8")
            tmp.replace(SUBJECT)
        except OSError:
            pass


def flyover(x1, y1, x2, y2):
    """A slow pass along the long side of a box: [(seconds after the cut, x, y, zoom, glide ticks)]."""
    w, h = x2 - x1, y2 - y1
    if max(w, h) < 50:  # small: one look, held
        return [(0, (x1 + x2) / 2, (y1 + y2) / 2, zoom_for(w, h), 90), (8, (x1 + x2) / 2, (y1 + y2) / 2, zoom_for(w, h), 60)]
    if w >= h * 16 / 9:
        zoom = zoom_for(50, h)
        span = (w - 60 / zoom + 10) if w > 60 / zoom else 0
        a, b = (x1 + 30 / zoom - 5, (y1 + y2) / 2), (x1 + 30 / zoom - 5 + span, (y1 + y2) / 2)
    else:
        zoom = zoom_for(w, 28)
        span = (h - 33.75 / zoom + 8) if h > 33.75 / zoom else 0
        a, b = ((x1 + x2) / 2, y1 + 17 / zoom - 4), ((x1 + x2) / 2, y1 + 17 / zoom - 4 + span)
    seconds = max(6, min(20, span / 6))  # about 6 tiles a second
    return [(0, a[0], a[1], zoom, 90), (2, b[0], b[1], zoom, int(seconds * 60)), (2 + seconds + 2, b[0], b[1], zoom, 30)]


def _look(x, y, zoom, glide):
    from . import rcon
    from .crew import _lua_value
    rcon.lua(f'rcon.print(remote.call("claude", "call", "camera", "look", {_lua_value(STREAMER)}, {x}, {y}, {zoom}, {glide}))',
             timeout=LOOK_TIMEOUT)


def _manual(now):
    try:
        hold = json.loads(HOLD.read_text())
        return hold if now < hold.get("until", 0) else None
    except (OSError, ValueError):
        return None


# runtime/alerts.json (agent/sentinel.py): kind -> (label, score, seconds it stays news)
ALERT_KINDS = {"hurt": ("攻撃を受けている", 95, 45), "worker": ("作業員がやられた", 85, 45),
               "lost": ("こわされた場所", 80, 90), "guard": ("タレットを置く場所", 50, 60)}


def _alerts(now):
    """Fresh alerts with a place: [{x, y, label, score}]."""
    try:
        data = json.loads(ALERTS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = data.get("alerts", []) if isinstance(data, dict) else data
    out = []
    for a in items if isinstance(items, list) else []:
        if not (isinstance(a, dict) and isinstance(a.get("x"), (int, float)) and isinstance(a.get("y"), (int, float))):
            continue
        label, score, keep = ALERT_KINDS.get(a.get("kind"), (None, 0, 0))
        if label and now - (a.get("time") or 0) < keep:
            out.append({"x": a["x"], "y": a["y"], "label": f"{label}: {where(a['x'], a['y'])}", "score": score,
                        "kind": a.get("kind")})
    return out


def _active_plan(boxes, x, y):
    """The plan the foreman last sent builders to (director.log), if the group is on its ground."""
    try:
        with open(RUNTIME / "logs" / "director.log", "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 6000))
            tail = f.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    found = re.findall(r"\d\d:\d\d:\d\d build (\S+): \d+ builders placing", tail)
    if found and found[-1] in boxes:
        x1, y1, x2, y2, _ = boxes[found[-1]]
        if x1 - 40 <= x <= x2 + 40 and y1 - 40 <= y <= y2 + 40:
            return found[-1]
    return None


FIGHT_WORDS = ("hp", "dead", "stage", "set (", "reloads", "falls back", "WITHDRAW", "retreat")


def _fighting(now, seconds=20):
    """The assault log shows a fight going on (not shopping, marching or waiting)."""
    if not _recent(ASSAULT_LOG, now, seconds):
        return False
    try:
        with open(ASSAULT_LOG, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 1500))
            tail = f.read().decode("utf-8", errors="replace").splitlines()[-4:]
    except OSError:
        return False
    return any(w in line for line in tail for w in FIGHT_WORDS)


def _recent(path, now, seconds):
    try:
        return now - path.stat().st_mtime < seconds
    except OSError:
        return False


def _news(now):
    """{plan: (kind, time)} for plans the narrator found finished, extended or rebuilt lately."""
    try:
        facts = json.loads(FACTS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {n: (k, t) for n, (k, t) in (facts.get("news") or {}).items() if now - t < 180}


# --- standing alone ----------------------------------------------------------------------

_default = {}


def shoot(status, state=None, threats=None):
    """For the director's loop: keep `state` (any dict) between calls. Never raises."""
    state = _default if state is None else state
    man = state.get("cameraman")
    if man is None:
        man = state["cameraman"] = Cameraman()
    try:
        man.shoot(status, threats)
    except Exception as error:  # the camera must never take the director down
        state["camera_error"] = f"{type(error).__name__}: {error}"


def dry(seconds=None):
    from . import crew
    moves = []
    man = Cameraman(move=lambda *a: moves.append(a))
    SUBJECT_WRITE = man._write
    man._write = lambda *a: None  # the HUD keeps showing the real camera
    end = time.time() + seconds if seconds else None
    last = None
    while not end or time.time() < end:
        status = crew.status()
        threats = json.loads(crew.call("threats") or "[]") or []
        threats = threats if isinstance(threats, list) else []
        man.shoot(status, threats)
        s = man.subject
        if s and (s.key, len(moves)) != last:
            last = (s.key, len(moves))
            print(time.strftime("%H:%M:%S"), f"{s.kind:9} {s.label}  score {s.score}", moves[-1] if moves else "", flush=True)
        time.sleep(3)
    del SUBJECT_WRITE


def selftest():
    g = globals()
    g["_manual"], g["_alerts"], g["_news"], g["_recent"] = (lambda now: None), (lambda now: []), (lambda now: {}), \
        (lambda path, now, seconds: False)
    g["_active_plan"] = lambda boxes, x, y: None
    g["_fighting"] = lambda now: False
    clock = [1000.0]
    moves = []
    seen = fake_sight(lambda cx, cy: 2)  # everything live
    man = Cameraman(move=lambda *a: moves.append(a), now=lambda: clock[0], sight=Sight(seen, now=lambda: clock[0]))
    man._write = lambda *a: None
    man.plans.boxes = {"factory": (-30, -140, 40, -25, 1400), "iron-2": (-56, -30, -24, -24, 160)}
    man.plans.refresh = lambda: man.plans.boxes
    man._count_rows = lambda boxes, now: None
    builders = {"つむぎ": {"x": -40, "y": -27, "doing": "place"}, "いろは": {"x": -38, "y": -28, "doing": "walk"}}

    def run(status, threats=(), dt=2.0):
        clock[0] += dt
        man.shoot(status, list(threats))
        return man.subject

    s = run(builders)
    assert s.kind == "build" and "鉄の製錬 第2列" in s.label, s
    s = run(builders, [{"x": 60, "y": -70, "count": 5}])
    assert s.kind == "build", "no cut within MIN_CUT"
    s = run(builders, [{"x": 60, "y": -70, "count": 5}], dt=MIN_CUT)
    assert s.kind == "fight", s
    cuts = len(moves)
    for _ in range(10):
        run(builders, [{"x": 60, "y": -70, "count": 5}], dt=1)
    assert len(moves) == cuts, "a fight that stays put is not re-aimed"
    s = run(builders, [], dt=25)
    assert s.kind == "fight", "a vanished fight lingers a moment"
    s = run(builders, [], dt=LINGER + 1)
    assert s.kind in ("aftermath", "build"), s
    # bin/look wins over everything.
    g["_manual"] = lambda now: {"x": 1, "y": 2, "until": now + 10}
    assert run(builders, [{"x": 60, "y": -70, "count": 9}], dt=10) is None
    g["_manual"] = lambda now: None
    s = run({}, dt=30)
    s = run({}, dt=30)
    assert s.kind in ("tour", "aftermath"), s
    # Cuts never come closer than MIN_CUT.
    times, last = [man.since], man.subject.key
    for i in range(60):
        threats = [{"x": 60 + 200 * (i % 2), "y": -70, "count": 3}]
        s = run(builders, threats, dt=1)
        if s and s.key != last:
            times.append(clock[0])
            last = s.key
    assert all(b - a >= MIN_CUT for a, b in zip(times, times[1:])), times
    # Zoom by extent.
    assert zoom_for(10, 10) > zoom_for(120, 60) >= 0.3
    path = flyover(-30, -140, 40, -25)
    assert path[0][0] == 0 and len(path) == 3 and path[1][4] >= 360, path
    sight_test()
    print("ok: scores, hold times, manual hold, no cut under", MIN_CUT, "s, zoom, flyover, live ground only")


def fake_sight(state):
    """A camera.sight stand-in: state(cx, cy) -> 0, 1 or 2 for each chunk."""
    def query(cx, cy, r):
        return "".join(str(state(x, y)) for y in range(cy - r, cy + r + 1) for x in range(cx - r, cx + r + 1))
    return query


def sight_test():
    clock = [5000.0]
    # Live ground: the base box x -320..320, y -480..160 (radars); charted further out; black past 640.
    def land(cx, cy):
        if -10 <= cx < 10 and -15 <= cy < 5:
            return 2
        return 1 if abs(cx) < 20 and abs(cy) < 40 else 0
    calls = []
    query = fake_sight(land)
    sight = Sight(lambda *a: calls.append(a) or query(*a), now=lambda: clock[0])
    assert sight.frame(0, -60, 0.5) == (0, -60, 0.5, ""), "inside the radars: as asked"
    n = len(calls)
    for _ in range(20):
        sight.frame(10, -70, 0.5)
    assert len(calls) == n, "reads are cached"
    clock[0] += SIGHT_TTL + 1
    sight.frame(0, -60, 0.5)
    assert len(calls) == n + 1, "and read again after SIGHT_TTL"
    # At the edge of the live ground: a wide view hangs out, a closer one fits.
    x, y, z, note = sight.frame(290, -60, 0.3)
    v = view(x, y, z)
    assert note in ("zoom", "shift") and sight.cover(*v)[0] >= VIS_MIN, (x, y, z, note)
    # Just outside it: slid back onto live ground, the subject still on screen.
    x, y, z, note = sight.frame(330, -60, 0.7)
    assert note == "shift" and x < 320 and abs(x - 330) <= 30 / z - 5, (x, y, z, note)
    # Far out (charted, out of radar range) and black ground: no view.
    assert sight.frame(-243, -937, 0.7) is None
    assert sight.frame(900, 900, 0.5) is None
    # No answer from the game: the look goes ahead as asked.
    blind_sight = Sight(lambda *a: None, now=lambda: clock[0])
    assert blind_sight.frame(-243, -937, 0.7)[3] == "unknown"
    broken = Sight(lambda *a: 1 / 0, now=lambda: clock[0])
    assert broken.frame(1, 2, 0.5)[3] == "unknown"
    # A decision reads at most READS cells; a read without answer ends the reading.
    counted = []
    capped = Sight(lambda *a: counted.append(a) or query(*a), now=lambda: clock[0])
    capped.budget = READS
    answers = [capped.frame(x, -60, 0.5) for x in range(0, 2000, 200)]
    assert len(counted) == READS and answers[-1][3] == "later", (counted, answers)
    stalled = []
    capped = Sight(lambda *a: stalled.append(a) and None, now=lambda: clock[0])
    capped.budget = READS
    for x in range(0, 2000, 200):
        capped.frame(x, -60, 0.5)
    assert len(stalled) == 1, stalled

    # The cameraman leaves out a fight on unseen ground and shows the builders instead.
    g = globals()
    moves = []
    man = Cameraman(move=lambda *a: moves.append(a), now=lambda: clock[0], sight=Sight(query, now=lambda: clock[0]))
    man._write = lambda *a: None
    man.plans.boxes = {"iron-2": (-56, -30, -24, -24, 160)}
    man.plans.refresh = lambda: man.plans.boxes
    man._count_rows = lambda boxes, now: None
    builders = {"つむぎ": {"x": -40, "y": -27, "doing": "place"}}
    far = [{"x": -243, "y": -937, "count": 9}]
    g["_nests"] = lambda: []
    clock[0] += 2
    man.shoot(builders, far)
    assert man.subject.kind == "build", man.subject
    assert all(math.dist(m[:2], (-243, -937)) > 100 for m in moves), moves
    assert any(k.startswith("fight:") for k in man.blind), man.blind
    # A followed subject that walks out of sight is dropped (no glide into the dark).
    man2 = Cameraman(move=lambda *a: moves.append(a), now=lambda: clock[0], sight=Sight(query, now=lambda: clock[0]))
    man2._write = lambda *a: None
    man2.plans.boxes, man2.plans.refresh, man2._count_rows = {}, (lambda: {}), (lambda boxes, now: None)
    scout = {"ゆき": {"x": 250, "y": -60, "doing": "walk"}}
    clock[0] += 2
    man2.shoot(scout)
    assert man2.subject.kind == "scout", man2.subject
    moves.clear()
    for step in range(12):
        clock[0] += MIN_CUT
        scout["ゆき"]["x"] += 40
        man2.shoot(scout)
    assert all(abs(m[0]) <= 330 for m in moves), moves
    assert man2.subject.kind != "scout", man2.subject
    # Every subject out of sight: the camera goes home, never into the dark.
    man3 = Cameraman(move=lambda *a: moves.append(a), now=lambda: clock[0],
                     sight=Sight(fake_sight(lambda cx, cy: 2 if (cx, cy) == (0, -2) or abs(cx) < 3 and -4 <= cy < 1 else 1),
                                 now=lambda: clock[0]))
    man3._write = lambda *a: None
    man3.plans.boxes = {"far": (500, 500, 560, 540, 100)}
    man3.plans.refresh = lambda: man3.plans.boxes
    man3._count_rows = lambda boxes, now: None
    moves.clear()
    clock[0] += 2
    man3.shoot({"つむぎ": {"x": 520, "y": 520, "doing": "place"}}, [{"x": 900, "y": 0, "count": 3}])
    assert man3.subject.key == "home" and moves and moves[-1][:2] == BASE, (man3.subject, moves)


def main():
    args = sys.argv[1:]
    if args[:1] == ["--dry"]:
        dry(float(args[1]) if len(args) > 1 else None)
    elif args == ["test"]:
        selftest()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
