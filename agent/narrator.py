"""Tell the viewers what the factory is doing: spoken lines and an always-on status HUD.

  bin/narrator              narrate (through bin/say's path: overlay, voice, chat) and keep the HUD fresh
  bin/narrator --dry [SEC]  print the lines and the HUD instead; touches nothing (optionally stop after SEC)
  bin/narrator hud          keep only the HUD fresh, say nothing
  bin/narrator once         one look at the game: the HUD text and what the factory waits for
  bin/narrator test         check event detection and wording without the game
  bin/narrator hud-remove   take the HUD sources out of the OBS scene

Reads only: one Lua query (lua/observe/narrator.lua) every few seconds, config/build-queue.json,
the plans and the tail of runtime/logs/director.log. Events are found by pure functions over
snapshots (narrator_events.py) and worded from templates (narrator_words.py). At most one line
every MIN_GAP seconds, never the same fact twice, silent when nothing changed; when the game or
OBS does not answer it keeps trying quietly. From another loop call tick(state) instead.
"""
import fcntl
import json
import os
import sqlite3
import sys
import time
import unicodedata

from . import narrator_digest as digest
from . import narrator_words as words
from . import rcon
from . import extent
from .narrator_events import MILESTONE, MINOR, PACKS, STATUS, URGENT, Event, _lost, building, detect, parse_log, waiting
from .paths import LUA, OVERLAY, ROOT, RUNTIME

QUEUE = ROOT / "config" / "build-queue.json"
DIRECTOR_LOG = RUNTIME / "logs" / "director.log"
ASSAULT_LOG = RUNTIME / "logs" / "assault.log"
FACTS = RUNTIME / "narrator-facts.json"     # the last look, for bin/streamfacts (the chatter's context)
SUBJECT = RUNTIME / "camera-subject.json"   # what the camera shows (agent/cameraman.py)
LOG = RUNTIME / "logs" / "narration.log"  # the lines said (narrator.log is the tmux window)
STATE = RUNTIME / "narrator.json"   # what was already said, so a restart does not repeat it
LOCK = RUNTIME / "narrator.lock"    # one narrator at a time
HUD_FILE = OVERLAY / "hud.txt"
THOUGHT = OVERLAY / "thought.txt"

OBSERVE_EVERY = 5     # seconds between looks at the game (and HUD refreshes)
HEAVY_EVERY = 30      # machine statuses and plan progress are counted this often
MIN_GAP = 40          # seconds between two spoken lines
STATUS_GAP = 75       # "waiting for" lines only after this much silence
STATUS_AGAIN = 900    # the same thing being waited for comes back no sooner, and only with new numbers
COOLDOWN = {"build_round": 240, "waiting": 180, "plan_progress": 120, "spm_record": 300,
            "radar_built": 600, "plan_repaired": 120}  # per kind
LAST_PIECES_AGAIN = 600  # "going to place the last pieces" of one plan at most this often
YIELD = 30            # stay quiet this long after someone else used bin/say
DOWN_AFTER = 60       # seconds without an answer before saying so
COOLDOWN["digest"] = digest.DIGEST_EVERY
# Thresholds are shares, not counts, so they hold while the factory grows.
OUTAGE_SHARE = 0.25   # "black-out" on the HUD: this share of machines has no power...
OUTAGE_DRAW = 0.01    # ...and the network draws less than this share of its capacity
FLOW_SHARE = 0.001    # items made at less than this share of all items per minute are left out of the facts
SPOKEN_KEEP = 400     # spoken keys remembered (the oldest go first); pruned at 1.5 x this
ROBOPORT = "@roboport:"  # pseudo-plans: one per planned roboport, counted until the first one stands

# The HUD: a narrow column left of the thought panel (which starts at x=286).
HUD_PANEL, HUD_TEXT = "HUD panel", "HUD text"
HUD_X, HUD_Y, HUD_W, HUD_PAD, HUD_FONT, HUD_LINE_H = 12, 46, 268, 10, 18, 26
HUD_LINES = 10
HUD_COLUMNS = 26      # half-width columns that fit; a full-width character counts as 2


# --- the game -----------------------------------------------------------------------------

def _list(value):
    return value if isinstance(value, list) else []  # an empty Lua table arrives as {}


def _dict(value):
    return value if isinstance(value, dict) else {}


class Collector:
    """Snapshots of the game. observe() returns None when the server does not answer."""

    def __init__(self):
        self.plans = {}       # name -> (mtime, {item: [x, y, x, y, ...]})
        self.progress = {}    # name -> {"done", "total", "at"}
        self.carried = {}     # the slow parts of the last heavy snapshot
        self.log_at = {}
        self.last_round, self.active = time.time(), None
        self.counters, self.moved = None, time.time()

    def _queue(self):
        try:
            return [n for n in json.loads(QUEUE.read_text(encoding="utf-8")) if isinstance(n, str)]
        except (OSError, ValueError):
            return []

    def _plan(self, name):
        path = ROOT / "plans" / f"{name}.json"
        try:
            mtime = path.stat().st_mtime
            if self.plans.get(name, (None,))[0] != mtime:
                entities = json.loads(path.read_text(encoding="utf-8"))["entities"]
                flat = {}  # item -> [x, y, x, y, ...]: the query stays small
                for e in entities:
                    flat.setdefault(e["item"], []).extend((e["x"], e["y"]))
                self.plans[name] = (mtime, flat)
                if name in self.progress:
                    self.progress[name]["at"] = 0  # regenerated: count again at the next heavy look
            return self.plans[name][1]
        except (OSError, ValueError, KeyError):
            return None

    def log_lines(self, path=DIRECTOR_LOG):
        """Lines written to a log since the last call (none on the first)."""
        try:
            size = path.stat().st_size
            at = self.log_at.get(path)
            if at is None or size < at:
                self.log_at[path] = size
                return []
            with open(path, "rb") as f:
                f.seek(at)
                raw = f.read(200000)
            keep = raw.rfind(b"\n") + 1  # a half-written line waits for the next call
            self.log_at[path] = at + keep
            return raw[:keep].decode("utf-8", errors="replace").splitlines()
        except OSError:
            return []

    def local(self):
        """Turrets, radars and evolution from the director's database (no game call)."""
        from . import streamfacts
        db = streamfacts._db_facts()
        return {k: db.get(k) for k in ("turrets", "radars", "radars_working", "evolution")}

    def db_progress(self, check):
        """{plan: {"done", "total"}} for `check` = {plan: {item: [x, y, x, y, ...]}}: what world.db
        has standing on each planned spot (the scheduler's rule for tiers, agent/schedule.py). No
        game call. {} when the database cannot be read: the last counts stay."""
        if not check:
            return {}
        from .schedule import HIGHER, key
        try:
            db = sqlite3.connect(f"file:{RUNTIME / 'world.db'}?mode=ro", uri=True, timeout=5)
            try:
                ent = {key(x, y): n for n, x, y in db.execute("select name, x, y from entity where force = 'player'")}
            finally:
                db.close()
        except sqlite3.Error:
            return {}
        out = {}
        for name, items in check.items():
            done = total = 0
            for item, at in items.items():
                ok = (item,) + tuple(HIGHER.get(item, ()))
                for i in range(0, len(at) - 1, 2):
                    total += 1
                    done += ent.get(key(at[i], at[i + 1])) in ok
            out[name] = {"done": done, "total": total}
        return out

    def db_power(self):
        """From the world database (the director syncs it every 15 s; no game call): machine statuses
        {name: {status: count}}, generating capacity in kW (generators and solar panels times their
        prototype's output, runtime/power-protos.json), a few generator positions and one pole for
        lua/observe/narrator.lua's power lookup (it no longer searches the map for them)."""
        out = {"status": {}, "cap": 0, "gens": [], "pole": None}
        try:
            db = sqlite3.connect(f"file:{RUNTIME / 'world.db'}?mode=ro", uri=True, timeout=2)
        except sqlite3.Error:
            return out
        try:
            for name, status, n in db.execute(
                    "select name, status, count(*) from machine where type in "
                    "('mining-drill', 'furnace', 'assembling-machine', 'lab', 'inserter') group by name, status"):
                out["status"].setdefault(name, {})["?" if status in (None, "-") else status] = n
            # Generators of the network with the most capacity first (a small island read as the
            # factory's power showed "0.0 MW" on the stream while the main grid ran).
            try:
                out["gens"] = [[x, y] for x, y in db.execute(
                    "select x, y from generator where net = (select net from generator group by net order by sum(kw) desc limit 1) limit 8")]
            except sqlite3.Error:
                out["gens"] = []
            if not out["gens"]:
                out["gens"] = [[x, y] for x, y in db.execute("select x, y from machine where type = 'generator' limit 8")]
            row = db.execute("select x, y from entity where type = 'electric-pole' and force = 'player' limit 1").fetchone()
            out["pole"] = list(row) if row else None
            protos = json.loads((RUNTIME / "power-protos.json").read_text(encoding="utf-8"))["entities"]
            for name, n in db.execute("select name, count(*) from entity where force = 'player' "
                                      "and type in ('generator', 'solar-panel') group by name"):
                out["cap"] += n * ((protos.get(name) or {}).get("gen_w") or 0) / 1000
        except (sqlite3.Error, OSError, ValueError, KeyError):
            pass
        finally:
            db.close()
        return out

    def observe(self, heavy=True, now=None, roboports=False):
        """roboports: also look at each planned roboport's spot (a point lookup each)."""
        now = now or time.time()
        queue = self._queue()
        check = {}
        if heavy:
            for name in queue:
                entities, known = self._plan(name), self.progress.get(name)
                stands = known and known["done"] >= known["total"]
                if entities and (not known or not stands or now - known["at"] > 600):
                    check[name] = entities
            if roboports:
                spots = digest.roboport_spots({n: self._plan(n) for n in queue})
                check.update({f"{ROBOPORT}{x},{y}": {"roboport": [x, y]} for x, y in spots})
        facts = self.db_power()
        # Plan progress is counted in world.db, not in the game: the entity lists of every unbuilt
        # plan (51,000 entities in the queue) went into one Lua call every 30 s, which timed out
        # after 8 s and held the server for as long (2026-12-20).
        arg = json.dumps({"plans": {}, "gens": facts["gens"], "pole": facts["pole"]}, separators=(",", ":"))
        code = f"local ARG = helpers.json_to_table([==[{arg}]==])\n" + (LUA / "observe" / "narrator.lua").read_text()
        try:
            raw = json.loads(rcon.lua(code, timeout=8))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        standing = []  # planned roboports that stand
        for name, result in self.db_progress(check).items():
            if name.startswith(ROBOPORT):
                if result["done"]:
                    standing.append(tuple(float(v) for v in name[len(ROBOPORT):].split(",")))
                continue
            self.progress[name] = {"done": result["done"], "total": result["total"], "at": now}
        if heavy:
            self.carried = {"status": facts["status"], "cap": facts["cap"]}
        power = _dict(raw.get("power"))
        counters = (_dict(raw.get("kills")), _dict(raw.get("losses")))
        if counters != self.counters:
            self.counters, self.moved = counters, now
        local = self.local() if heavy or not self.carried.get("local") else self.carried["local"]
        self.carried["local"] = local
        return {
            "played": raw.get("played") or 0, "rockets": raw.get("rockets") or 0,
            "turrets": local.get("turrets"), "radars": local.get("radars"), "evolution": local.get("evolution"),
            "research": raw.get("research") if isinstance(raw.get("research"), dict) else None,
            "queue": _list(raw.get("queue")), "researched": _list(raw.get("researched")),
            "unlocks": {k: _list(v) for k, v in _dict(raw.get("unlocks")).items()},
            "made": _dict(raw.get("made")), "flow": _dict(raw.get("flow")), "fluids": _dict(raw.get("fluids")),
            "power": {"used": power.get("used") or 0, "made": power.get("made") or 0,
                      "cap": self.carried.get("cap") or 0},
            "kills": counters[0], "losses": counters[1], "calm": now - self.moved,
            "status": self.carried.get("status") or {},
            "plans": [dict(self.progress[n], name=n) for n in queue if n in self.progress],
            "round_age": now - self.last_round, "active": self.active,
            "roboports": standing,
        }


# --- the HUD ------------------------------------------------------------------------------

def _width(text):
    return sum(2 if unicodedata.east_asian_width(ch) in "WFA" else 1 for ch in text)


def fit(text, columns=HUD_COLUMNS):
    if _width(text) <= columns:
        return text
    while text and _width(text) > columns - _width("…"):
        text = text[:-1]
    return text + "…"


def _played(ticks):
    minutes = int(ticks // 3600)
    return f"{minutes // 60}時間{minutes % 60:02d}分" if minutes >= 60 else f"{minutes}分"


def _ago(seconds):
    if seconds < 90:
        return "いま"
    if seconds < 3600:
        return f"{int(seconds // 60)}分前"
    return f"{int(seconds // 3600)}時間前"


def hud_lines(snapshot, fresh=True, now=None, attack_at=None, camera=None):
    """The HUD text for a snapshot (pure). Always HUD_LINES lines so the panel keeps its size."""
    now = now or time.time()
    research = snapshot.get("research")
    if research:
        percent = f" {int(research['progress'] * 100)}%"
        line1 = "研究 " + fit(words.tech_name(research["name"]), HUD_COLUMNS - 5 - len(percent)) + percent
    else:
        line1 = "研究 なし"
    flow = snapshot.get("flow") or {}
    packs = [(words.PACK_COLOURS[p], flow.get(p, 0)) for p in PACKS if flow.get(p, 0) >= 0.05]
    line2 = "科学 " + (" ".join(f"{c}{n:.0f}" for c, n in packs) or "0") + " /分"
    if _width(line2) > HUD_COLUMNS:
        line2 = f"科学パック 計{sum(n for _, n in packs):.0f} /分"
    line3 = f"鉄板 {flow.get('iron-plate', 0):.0f} 銅板 {flow.get('copper-plate', 0):.0f} /分"
    power = snapshot.get("power") or {}
    used, cap = power.get("used", 0) / 1000, power.get("cap", 0) / 1000
    line4 = f"電力 {used:.1f} / {cap:.0f} MW"
    if cap and used < OUTAGE_DRAW * cap and outage(snapshot.get("status")):
        line4 = f"電力 停電中! / {cap:.0f} MW"
    plan = building(snapshot)
    if plan:
        count = f" {plan['done']}/{plan['total']}"
        line5 = "建設 " + fit(words.plan_name(plan["name"]), HUD_COLUMNS - 5 - len(count)) + count
    else:
        line5 = "建設 すべて完了" if snapshot.get("plans") else "建設 予定なし"
    parts = []
    if snapshot.get("turrets") is not None:
        parts.append(f"砲台{snapshot['turrets']}")
    if snapshot.get("evolution") is not None:
        parts.append(f"敵進化{snapshot['evolution'] * 100:.1f}%")
    line6 = "防衛 " + (" ".join(parts) or "-")
    line7 = "襲撃 " + (_ago(now - attack_at) if attack_at else "まだ記録なし")
    line8 = "時間 " + _played(snapshot.get("played") or 0) if fresh else "サーバー応答待ち…"
    line9 = "いま映しているもの:"
    line10 = "▶ " + (camera or "工場の見回り")
    return [fit(line) for line in (line1, line2, line3, line4, line5, line6, line7, line8, line9, line10)]


def outage(status):
    """Whether so many machines have no power that the factory is dark (a share, not a count)."""
    machines = sum(n for c in (status or {}).values() for n in c.values())
    dark = sum(c.get("no_power", 0) for c in (status or {}).values())
    return bool(machines) and dark >= OUTAGE_SHARE * machines


def write_hud(lines):
    OVERLAY.mkdir(parents=True, exist_ok=True)
    tmp = HUD_FILE.with_suffix(".tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    os.replace(tmp, HUD_FILE)


def ensure_hud(lines=HUD_LINES):
    """Create (or repair) the HUD's panel and text source in the OBS scene. Idempotent; touches
    no other scene item. Raises when OBS cannot be reached."""
    from . import obs

    client = obs.connect()
    try:
        HUD_FILE.parent.mkdir(parents=True, exist_ok=True)
        HUD_FILE.touch()
        wanted = [
            (HUD_PANEL, "color_source_v3",
             {"color": 0xB8000000, "width": HUD_W, "height": HUD_LINE_H * lines + 2 * HUD_PAD},
             (HUD_X, HUD_Y)),
            (HUD_TEXT, "text_ft2_source_v2",
             {"from_file": True, "text_file": str(HUD_FILE),
              "font": {"face": "Noto Sans CJK JP", "style": "Bold", "size": HUD_FONT, "flags": 1},
              "antialiasing": True, "outline": False, "drop_shadow": False},
             (HUD_X + HUD_PAD, HUD_Y + HUD_PAD)),
        ]
        existing = {i["inputName"] for i in client.get_input_list().inputs}
        in_scene = {i["sourceName"] for i in client.get_scene_item_list(obs.SCENE).scene_items}
        for name, kind, settings, (x, y) in wanted:
            if name not in existing:
                client.create_input(obs.SCENE, name, kind, settings, True)
            else:
                client.set_input_settings(name, settings, overlay=True)
                if name not in in_scene:
                    client.create_scene_item(obs.SCENE, name)
            item = client.get_scene_item_id(obs.SCENE, name).scene_item_id
            client.set_scene_item_transform(obs.SCENE, item, {"positionX": x, "positionY": y})
            client.set_scene_item_enabled(obs.SCENE, item, True)
    finally:
        client.disconnect()


def remove_hud():
    from . import obs

    client = obs.connect()
    try:
        existing = {i["inputName"] for i in client.get_input_list().inputs}
        for name in (HUD_TEXT, HUD_PANEL):
            if name in existing:
                client.remove_input(name)
    finally:
        client.disconnect()


# --- the narrator -------------------------------------------------------------------------

class Narrator:
    def __init__(self, dry=False, speak=True, hud=True, out=None):
        self.dry, self.speaking, self.hud = dry, speak, hud
        self.out = out or (lambda line: print(line, flush=True))
        self.collector = Collector()
        self.prev, self.mem = None, {}
        self.spoken = {}          # key -> [time, sig]
        self.explained = []       # plans whose purpose was already told
        self.variant = {}         # last template used per kind
        self.pending = {}         # key -> (event, born)
        self.kind_at = {}
        self.last_pieces = {}     # plan -> when "the last pieces" of it were last told
        self.last_line = 0.0
        self.last_observe = self.last_heavy = self.last_obs_check = self.last_save = 0.0
        self.silent_since, self.told_down = None, False
        self.hud_text, self.hud_ready = None, False
        self.active = True
        self._lock = None
        if not dry:
            self._lock = open(LOCK, "w")
            try:
                fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                self.active = False
                self._log("another narrator is running; this one stays idle")
            self._load()

    # state on disk

    def _load(self):
        try:
            state = json.loads(STATE.read_text(encoding="utf-8"))
            self.mem, self.spoken = state["mem"], state["spoken"]
            self.explained, self.variant = state.get("explained", []), state.get("variant", {})
        except (OSError, ValueError, KeyError):
            pass

    def _save(self, now):
        self.last_save = now
        if self.dry or not self.active:
            return
        if len(self.spoken) > SPOKEN_KEEP * 3 // 2:
            newest = sorted(self.spoken.items(), key=lambda kv: kv[1][0])[-SPOKEN_KEEP:]
            self.spoken = dict(newest)
        try:
            tmp = STATE.with_suffix(".tmp")
            tmp.write_text(json.dumps({"mem": self.mem, "spoken": self.spoken, "explained": self.explained,
                                       "variant": self.variant}, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, STATE)
        except OSError:
            pass

    def _log(self, message):
        line = f"{time.strftime('%H:%M:%S')} {message}"
        if self.dry:
            self.out(line)
            return
        try:
            with open(LOG, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    # one pass

    def tick(self, now=None):
        """Call as often as you like; it looks at the game every OBSERVE_EVERY seconds. Never raises."""
        if not self.active:
            return
        now = now or time.time()
        if now - self.last_observe < OBSERVE_EVERY:
            return
        self.last_observe = now
        try:
            self._pass(now)
        except Exception as error:  # a narrator must never take its host loop down
            self._log(f"error: {type(error).__name__}: {error}")

    def _pass(self, now):
        heavy = now - self.last_heavy >= HEAVY_EVERY
        snapshot = self.collector.observe(heavy, now, roboports=not self.mem.get("roboport_at"))
        if snapshot is None:
            self.silent_since = self.silent_since or now
            if self.prev:
                self._show(self._hud(self.prev, now, fresh=False), now)
            if not self.told_down and now - self.silent_since >= DOWN_AFTER and self.prev:
                self.told_down = True
                self._say(words.LINK_DOWN, "link", now)
            return
        if heavy:
            self.last_heavy = now
        if self.told_down:
            self._say(words.LINK_UP, "link", now)
        self.silent_since, self.told_down = None, False

        log = parse_log(self.collector.log_lines() + self.collector.log_lines(ASSAULT_LOG))
        for entry in log:
            if entry["type"] == "round":
                self.collector.last_round, self.collector.active = now, entry["plan"]
                snapshot.update(round_age=0, active=entry["plan"])
        if any(e["type"] == "near" for e in log) or (self.prev and _lost(snapshot)[0] > _lost(self.prev)[0]):
            self.mem["attack_at"] = now
        hit = _last_hit()
        if hit and hit > (self.mem.get("attack_at") or 0):
            self.mem["attack_at"] = hit
        events, self.mem = detect(self.prev, snapshot, self.mem, log=log, notable=words.NOTABLE)
        if _assault_busy(now):  # kills out at a nest are the assault team's, not an attack on the base
            events = [e for e in events if not (e.kind == "attack" and not e.data["buildings"])]
        news = {n: v for n, v in (self.mem.get("news") or {}).items() if now - v[1] < 600}
        for e in events:
            if e.kind in ("plan_done", "plan_extended", "plan_repaired"):
                news[e.data["plan"]] = [e.kind, now]  # the camera flies over it (agent/cameraman.py)
        self.mem["news"] = news
        self.prev = snapshot
        events += self._roboport(snapshot, now)
        self.offer(events, now)
        self._clears(now)
        self._digest(snapshot, now)
        self._show(self._hud(snapshot, now), now)
        self._facts(snapshot, now)
        self.speak_one(now)
        if now - self.last_save > 60:
            self._save(now)

    def _roboport(self, snapshot, now):
        """The first roboport that stands: a milestone line, the camera goes there when it is said."""
        if self.mem.get("roboport_at") or not snapshot.get("roboports"):
            return []
        x, y = snapshot["roboports"][0]
        self.mem["roboport_at"] = now
        return [Event("roboport", "roboport:first", MILESTONE, {
            "x": x, "y": y, "label": f"最初のロボポート: {digest.where(x, y)}",
            "text": "最初のロボポートが立ったのだ！これからは建設ロボットが空を飛んで建ててくれるのだ。"}, ttl=600)]

    def _clears(self, now):
        """A nest the assault team just destroyed: the camera looks at the place (the team says it)."""
        if self.dry:
            return
        assault = digest._read(digest.ASSAULT, now)
        if assault is None:
            return
        memory = self.mem.setdefault("camera", {})
        for x, y in digest.new_clears(assault, memory)[-1:]:
            if digest.hint(x, y, f"巣をつぶした: {digest.where(x, y)}", now, memory=memory):
                self._log(f"camera: cleared nest at {x:.0f},{y:.0f}")

    def _digest(self, snapshot, now):
        """Every DIGEST_EVERY seconds one progress fact; more important lines go first (speak_one)."""
        if any(e.kind == "digest" for e, _ in self.pending.values()):
            return
        memory = self.mem.setdefault("digest", {})
        if now - memory.get("at", 0) < digest.DIGEST_EVERY or now - memory.get("tried", 0) < digest.RETRY:
            return
        memory["tried"] = now
        found = digest.pick(digest.facts(now, snapshot), memory)
        if found:
            topic, value, text = found
            self.pending[f"digest:{topic}:{now:.0f}"] = (Event(
                "digest", f"digest:{topic}:{now:.0f}", MINOR, {"topic": topic, "value": value, "text": text},
                ttl=digest.DIGEST_EVERY / 3), now)

    def offer(self, events, now):
        """Queue what is new; drop status facts that are no longer true."""
        current = {e.key for e in events}
        for key in [k for k, (e, _) in self.pending.items() if e.prio == STATUS and k not in current]:
            del self.pending[key]
        for event in events:
            told = self.spoken.get(event.key)
            if told and event.once and event.prio != STATUS:
                continue
            if told and event.prio == STATUS and (told[1] == _plain(event.sig) or now - told[0] < STATUS_AGAIN):
                continue
            born = self.pending.get(event.key, (None, now))[1]
            self.pending[event.key] = (event, born)

    def _camera(self, now):
        try:
            subject = json.loads(SUBJECT.read_text(encoding="utf-8"))
            return subject.get("label") if now - subject.get("time", 0) < 120 else None
        except (OSError, ValueError):
            return None

    def _hud(self, snapshot, now, fresh=True):
        return hud_lines(snapshot, fresh, now=now, attack_at=self.mem.get("attack_at"), camera=self._camera(now))

    def _facts(self, snapshot, now):
        """The last look for bin/streamfacts: plain data, names still internal."""
        if self.dry:
            return
        plan = building(snapshot)
        at = None
        if plan:
            flat = self.collector.plans.get(plan["name"], (None, {}))[1]
            xs = [v for coords in flat.values() for v in coords[0::2]]
            ys = [v for coords in flat.values() for v in coords[1::2]]
            if xs:
                xs.sort(), ys.sort()
                at = (xs[len(xs) // 2], ys[len(ys) // 2])
        states = self.mem.get("plans") or {}
        facts = {
            "time": now, "played": snapshot.get("played"), "research": snapshot.get("research"),
            "flow": _notable_flow(snapshot.get("flow") or {}),
            "power": snapshot.get("power"),
            "no_power": sum(c.get("no_power", 0) for c in (snapshot.get("status") or {}).values()),
            "building": dict(name=plan["name"], done=plan["done"], total=plan["total"],
                             at=at or tuple(extent.extent()["centre"])) if plan else None,
            "next": [p["name"] for p in snapshot.get("plans") or [] if p["done"] < p["total"]][1:4],
            "finished": [n for n, st in states.items() if st.get("settled")][-5:],
            "fight_at": self.mem.get("attack_at"), "rockets": snapshot.get("rockets"),
            "news": self.mem.get("news") or {},
        }
        try:
            tmp = FACTS.with_suffix(".tmp")
            tmp.write_text(json.dumps(facts, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, FACTS)
        except OSError:
            pass

    def speak_one(self, now):
        for key in [k for k, (e, born) in self.pending.items() if e.prio != STATUS and now - born > e.ttl]:
            del self.pending[key]
        if not self.speaking:
            return
        urgent = any(e.prio == URGENT for e, _ in self.pending.values())
        if not urgent and (now - self.last_line < MIN_GAP or self._someone_else_spoke(now)):
            return
        for key, (event, born) in sorted(self.pending.items(), key=lambda kv: (kv[1][0].prio, kv[1][1])):
            if urgent and event.prio != URGENT:
                break
            final = event.kind == "build_round" and event.data.get("left") == 0
            if final and now - self.last_pieces.get(event.data["plan"], -1e9) < LAST_PIECES_AGAIN:
                del self.pending[key]  # the same last pieces again: a round that keeps failing
                continue
            if not final and now - self.kind_at.get(event.kind, 0) < COOLDOWN.get(event.kind, 0):
                continue
            if event.prio == STATUS and now - self.last_line < STATUS_GAP:
                continue
            if event.kind == "build_round":
                event.data["first"] = event.data["plan"] not in self.explained
            text = event.data["text"] if event.kind not in words.TEMPLATES else words.line(event, self.variant)
            del self.pending[key]
            self.spoken[key] = [now, _plain(event.sig)]
            self.kind_at[event.kind] = now
            if event.kind == "build_round" and event.data["first"]:
                self.explained.append(event.data["plan"])
            if final:
                self.last_pieces[event.data["plan"]] = now
            if event.kind == "plan_done":  # older news about a finished plan is stale
                for other in [k for k, (e, _) in self.pending.items() if e.data.get("plan") == event.data["plan"]]:
                    del self.pending[other]
            if event.kind == "digest":
                memory = self.mem.setdefault("digest", {})
                digest.mark(memory, event.data["topic"], event.data["value"], text, now)
                memory["at"] = now
            if "x" in event.data and "label" in event.data and not self.dry:
                digest.hint(event.data["x"], event.data["y"], event.data["label"], now,
                            memory=self.mem.setdefault("camera", {}))
            self._say(text, event.kind, now, urgent=event.prio == URGENT)
            self._save(now)
            return

    # output

    def _someone_else_spoke(self, now):
        """Routine lines wait while another line plays or waits in the speech queue, and a
        while after someone else's line (a typed bin/say, the chatter)."""
        if self.dry:
            return False
        from . import narrator_speech
        playing, waiting = narrator_speech.busy(now)
        if playing or waiting:
            return True
        other = max(narrator_speech.last_started(narrator_speech.MANUAL), narrator_speech.last_started(narrator_speech.CHATTER))
        return now - other < YIELD

    def _say(self, text, kind, now, urgent=False):
        self.last_line = now
        self._log(f"[{kind}] {text}")
        if self.dry:
            return
        from . import narrator_speech, say
        narrator_speech.say(say.redact(text), narrator_speech.ALERT if urgent else narrator_speech.ROUTINE)

    def _show(self, lines, now):
        if not self.hud:
            return
        text = "\n".join(lines)
        if self.dry:
            if text != self.hud_text and now - self.last_obs_check >= 30:
                self.last_obs_check = now
                self.hud_text = text
                self.out("  HUD | " + "\n      | ".join(lines))
            return
        if text != self.hud_text:
            try:
                write_hud(lines)
                self.hud_text = text
            except OSError:
                pass
        # OBS may start later, or `bin/obs setup` may have dropped the sources: look again now and then.
        if now - self.last_obs_check >= (120 if self.hud_ready else 15):
            self.last_obs_check = now
            try:
                ensure_hud(len(lines))
                self.hud_ready = True
            except Exception:
                self.hud_ready = False


def _notable_flow(flow):
    """The items made at a rate worth mentioning: at least FLOW_SHARE of everything made per minute."""
    total = sum(v for v in flow.values() if isinstance(v, (int, float)))
    return {k: v for k, v in flow.items() if isinstance(v, (int, float)) and v > 0 and v >= FLOW_SHARE * total}


def _assault_busy(now):
    try:
        return now - ASSAULT_LOG.stat().st_mtime < 180
    except OSError:
        return False


def _last_hit():
    """When agent/sentinel.py last saw something of ours hit or destroyed (runtime/alerts.json)."""
    try:
        data = json.loads((RUNTIME / "alerts.json").read_text(encoding="utf-8"))
        return max((a.get("time") or 0 for a in data.get("alerts", [])
                    if isinstance(a, dict) and a.get("kind") in ("hurt", "lost", "worker")), default=None)
    except (OSError, ValueError, AttributeError):
        return None


def _plain(sig):
    return json.loads(json.dumps(sig))


_default = {}


def tick(state=None, **options):
    """One narrator pass for a host loop (the director): keep `state` between calls."""
    state = _default if state is None else state
    narrator = state.get("narrator")
    if narrator is None:
        narrator = state["narrator"] = Narrator(**options)
    narrator.tick()


def loop(seconds=None, **options):
    narrator = Narrator(**options)
    if not narrator.active:
        sys.exit("another narrator is already running")
    end = time.time() + seconds if seconds else None
    while not end or time.time() < end:
        narrator.tick()
        time.sleep(1)


# --- checks -------------------------------------------------------------------------------

def selftest():
    base = {
        "played": 216000 * 2 - 100, "research": {"name": "engine", "progress": 0.4},
        "queue": ["engine", "fluid-handling"], "researched": ["automation"],
        "unlocks": {"engine": ["engine-unit"], "fluid-handling": ["storage-tank", "pump"]},
        "made": {"iron-plate": 100}, "flow": {"iron-plate": 400, "automation-science-pack": 10},
        "fluids": {}, "power": {"used": 2000, "made": 2000, "cap": 9000},
        "kills": {"small-biter": 5, "character": 1}, "losses": {"character": 17}, "calm": 500,
        "status": {"lab": {"working": 8}}, "plans": [{"name": "factory", "done": 500, "total": 1066}],
        "round_age": 10,
    }

    def step(prev=base, log=(), mem=None, **changes):
        events, mem = detect(prev, dict(prev or base, **changes), mem, log=parse_log(log), notable=words.NOTABLE)
        return {e.kind: e for e in events}, mem

    assert step(prev=None)[0] == {}, "the first snapshot is not news"
    assert step()[0] == {}, "nothing changed, nothing to say"
    found, _ = step(researched=["automation", "engine"], research={"name": "fluid-handling", "progress": 0})
    assert set(found) == {"research_done"} and found["research_done"].data["next"] == "fluid-handling"
    assert set(step(research={"name": "fluid-handling", "progress": 0})[0]) == {"research_started"}
    # Plans: done only after two full counts in a row, once; then extended or rebuilt, never "done" again.
    def looks(*counts, mem=None, losses=None):
        """Feed (done, total) counts of the plan "factory" one look after another; the kinds said."""
        said, prev = [], base
        for i, (done, total) in enumerate(counts):
            cur = dict(base, plans=[{"name": "factory", "done": done, "total": total}],
                       losses=dict(base["losses"], **(losses[i] if losses else {})))
            events, mem = detect(prev, cur, mem, notable=words.NOTABLE)
            said += [e.kind for e in events if e.kind.startswith("plan_")]
            prev = cur
        return said, mem
    assert looks((500, 1066), (1066, 1066))[0] == [], "one full count is not enough (a round only went out)"
    said, mem = looks((500, 1066), (1066, 1066), (1066, 1066), (1066, 1066))
    assert said == ["plan_done"], said
    assert looks((1066, 1066), (1066, 1066))[0] == [], "standing when first seen: not news"
    said, _ = looks((1000, 1066), (1066, 1066), mem=mem)
    assert said == [], "damaged and repaired before a second full count"
    said, _ = looks((1000, 1066), (1066, 1066), (1066, 1066), mem=mem, losses=[{}, {"stone-furnace": 3}, {"stone-furnace": 3}])
    assert said == ["plan_repaired"], said
    said, _ = looks((1066, 1200), (1150, 1200), (1200, 1200), (1200, 1200), mem=mem)
    assert said == ["plan_extended"], "a regenerated, bigger plan is an extension, not a new plan: " + str(said)
    rebuilt = [e for e in detect(dict(base, plans=[{"name": "factory", "done": 1066, "total": 1066}]),
                                 dict(base, plans=[{"name": "factory", "done": 1066, "total": 1066}],
                                      losses={"character": 17, "gun-turret": 2}), {
                                     "plans": {"factory": {"ann": 1066, "full": True, "settled": False, "dipped": True,
                                                           "at": None, "n": 0, "lost": 0}}})[0] if e.kind == "plan_repaired"]
    assert rebuilt and rebuilt[0].data["biters"], "losses since it stood: biter damage"
    assert step(plans=[{"name": "factory", "done": 540, "total": 1066}])[0]["plan_progress"].data["percent"] == 50
    found, _ = step(log=["20:00:00 result: nest cleared; left in the nest area: 0 spawners",
                         "20:00:00 kills: {'small-biter': 24, 'spitter-spawner': 2, 'biter-spawner': 1}; lost: nothing"])
    assert found["assault"].data["spawners"] == 3 and found["assault"].data["result"] == "cleared"
    lit = {"lab": {"working": 8}, "assembling-machine-1": {"working": 20}}
    dark = {"lab": {"no_power": 8}, "assembling-machine-1": {"no_power": 20}}
    _, mem = step(power={"used": 2000, "made": 2000, "cap": 9000}, status=lit)
    found, mem = step(mem=mem, power={"used": 0, "made": 0, "cap": 9000}, status=dark)
    assert "power_out" in found, found
    found, mem = step(prev=dict(base, power={"used": 0, "cap": 9000}, status=dark), mem=mem,
                      power={"used": 2500, "made": 2500, "cap": 9000}, status=lit)
    assert "power_back" in found and "power_out" not in found, found
    _, mem = step(radars=2)
    assert "radar_built" in step(mem=mem, radars=3)[0]
    assert "radar_built" not in step(mem=dict(mem, radars=3), radars=2)[0], "a radar lost is not a radar built"
    assert "rocket_launched" in step(mem={"rockets": 0}, rockets=1)[0]
    two = [{"name": "defense-1-ne", "done": 1, "total": 150}, {"name": "factory", "done": 500, "total": 1066}]
    assert building(dict(base, plans=two))["name"] == "defense-1-ne"
    assert building(dict(base, plans=two, active="factory"))["name"] == "factory", "where the builders are"
    assert building(dict(base, plans=two, active="factory", round_age=900))["name"] == "defense-1-ne"
    found, mem = step(flow={"automation-science-pack": 14, "logistic-science-pack": 6})
    assert set(found) == {"spm_record"} and mem["spm"] == 20
    assert step(mem=mem, flow={"automation-science-pack": 15, "logistic-science-pack": 6})[0] == {}
    assert step(made={"iron-plate": 100, "engine-unit": 1, "wood": 3})[0]["first_product"].data["item"] == "engine-unit"
    assert step(fluids={"crude-oil": 50})[0]["first_product"].data["item"] == "crude-oil"
    fight = {"small-biter": 9, "character": 1}
    assert step(kills=fight, calm=3)[0] == {}, "still fighting"
    found, mem = step(kills=fight, calm=25)
    assert found["attack"].data == {"kills": 4, "buildings": 0, "workers": 0}
    assert step(prev=dict(base, kills=fight), mem=mem)[0] == {}, "one fight, one line"
    found, _ = step(kills=fight, losses={"character": 18, "gun-turret": 2}, calm=30)
    assert found["attack"].data == {"kills": 4, "buildings": 2, "workers": 1}
    assert step(played=216000 * 2 + 5)[0]["hour"].data["hours"] == 2
    log = ["18:53:56 build factory: 5 builders placing 40, 151 left for later",
           "18:54:15 つむぎ has nothing to do: storing items and leaving",
           "18:55:01 enemies near: 3 at 40,-80, 2 at 44,-82, 7 at -251,87", "18:55:02 enemies near: 3 at 40,-80"]
    found, _ = step(log=log)
    assert found["build_round"].data["placing"] == 40 and found["build_round"].data["done"] == 500
    assert found["enemies_near"].data["count"] == 5 and len(found) == 2
    causes = [e.data["cause"] for e in waiting(dict(
        base, round_age=300, research=None, queue=[], power={"used": 8800, "cap": 9000},
        status={"lab": {"missing_science_packs": 6, "no_power": 4},
                "assembling-machine-1": {"item_ingredient_shortage": 22, "full_output": 3},
                "electric-mining-drill": {"working": 10, "waiting_for_space_in_destination": 17}}))]
    assert causes == ["low_power", "labs_starved", "build_waiting", "research_idle", "no_power", "shortage",
                      "drills_blocked"], causes

    # Every template renders, in character and short enough for the three-line panel.
    samples = [
        Event("research_done", "k", 1, {"tech": "engine", "unlocks": ["engine-unit"], "next": "fluid-handling"}),
        Event("research_done", "k", 1, {"tech": "mining-productivity-2", "unlocks": [], "next": None}),
        Event("research_done", "k", 1, {"tech": "some-mod-tech", "unlocks": ["pump", "storage-tank"], "next": None}),
        Event("research_started", "k", 3, {"tech": "railway", "unlocks": ["rail", "locomotive", "cargo-wagon", "iron-stick"]}),
        Event("plan_done", "k", 1, {"plan": "factory", "total": 1066}),
        Event("plan_progress", "k", 3, {"plan": "defense-9-far", "done": 540, "total": 1066, "left": 526, "percent": 50}),
        Event("build_round", "k", 2, {"plan": "factory", "builders": 6, "placing": 149, "left": 191, "first": True}),
        Event("build_round", "k", 2, {"plan": "iron-2", "builders": 2, "placing": 12, "left": 0, "first": False}),
        Event("plan_done", "k", 1, {"plan": "defense-0-iron", "total": 5}),
        Event("plan_done", "k", 1, {"plan": "defense-auto-03", "total": 2}),
        Event("plan_done", "k", 1, {"plan": "radar-1", "total": 55}),
        Event("plan_extended", "k", 2, {"plan": "factory", "total": 1421, "added": 30}),
        Event("plan_repaired", "k", 2, {"plan": "coal-1", "total": 223, "biters": True}),
        Event("plan_repaired", "k", 2, {"plan": "coal-1", "total": 223, "biters": False}),
        Event("assault", "k", 1, {"result": "cleared", "spawners": 3}),
        Event("assault", "k", 1, {"result": "cleared", "spawners": 1}),
        Event("assault", "k", 1, {"result": "withdrawn", "spawners": 0}),
        Event("power_out", "k", 0, {"machines": 140}), Event("power_back", "k", 1, {"mw": 2.9}),
        Event("radar_built", "k", 3, {"radars": 8, "new": 1}),
        Event("rocket_launched", "k", 0, {"rockets": 1}), Event("rocket_launched", "k", 0, {"rockets": 3}),
        Event("first_product", "k", 2, {"item": "satellite"}), Event("first_product", "k", 2, {"item": "space-science-pack"}),
        Event("spm_record", "k", 2, {"spm": 22.5}), Event("first_product", "k", 2, {"item": "engine-unit"}),
        Event("attack", "k", 1, {"kills": 4, "buildings": 0, "workers": 0}),
        Event("attack", "k", 1, {"kills": 4, "buildings": 2, "workers": 1}),
        Event("attack", "k", 1, {"kills": 3, "buildings": 0, "workers": 1}),
        Event("attack", "k", 1, {"kills": 0, "buildings": 0, "workers": 2}),
        Event("enemies_near", "k", 0, {"count": 5}), Event("hour", "k", 3, {"hours": 2, "researched": 12}),
    ] + waiting(dict(base, round_age=300, research=None, queue=[], power={"used": 8800, "cap": 9000},
                     status={"lab": {"missing_science_packs": 6, "no_power": 4},
                             "assembling-machine-1": {"item_ingredient_shortage": 22},
                             "electric-mining-drill": {"waiting_for_space_in_destination": 17}}))
    count = 0
    for event in samples:
        for text in words.TEMPLATES[event.kind](event.data):
            count += 1
            assert text.rstrip("！。…").endswith("のだ"), text
            assert _width(text) <= 3 * 76 - 12, text
            assert not any(bad in text for bad in ("/", "\\", "@", "None", "{", "}")), text
            if event.kind == "build_round":
                assert "完成" not in text, "a round going out is not a finished plan: " + text
            if event.data.get("plan", "").startswith(("defense-0", "defense-auto")):
                assert "緊急タレット" in text and "防衛線" not in text, text
            print(f"  {event.kind:17} {text}")
    full = dict(base, turrets=22, evolution=0.0689)
    for lines in (hud_lines(full, now=5000, attack_at=4000, camera="建設中: 鉄の採掘場 第3区の北のはし"),
                  hud_lines(dict(base, research=None, plans=[]), fresh=False)):
        assert len(lines) == HUD_LINES, lines
        for line in lines:
            assert _width(line) <= HUD_COLUMNS, line
    print("\n".join(hud_lines(full, now=5000, attack_at=4000, camera="建設中: メインバス")))

    # The scheduler: one line per MIN_GAP, a fact once, the important one first.
    said = []
    narrator = Narrator(dry=True, hud=False, out=lambda line: said.append(line))
    narrator.offer([Event("plan_progress", "a", 3, {"plan": "factory", "done": 1, "total": 4, "left": 3, "percent": 25}),
                    Event("plan_done", "b", 1, {"plan": "iron-2", "total": 160})], 1000)
    narrator.speak_one(1000)
    narrator.speak_one(1010)
    assert len(said) == 1 and "[plan_done]" in said[0], said
    narrator.offer([Event("plan_done", "b", 1, {"plan": "iron-2", "total": 160})], 1020)
    narrator.speak_one(1000 + MIN_GAP)
    assert len(said) == 2 and "[plan_progress]" in said[1], said
    narrator.speak_one(1000 + 3 * MIN_GAP)
    assert len(said) == 2, "nothing new, nothing said"
    status = Event("waiting", "wait:no_power", STATUS, {"cause": "no_power", "machines": 6}, sig=6)
    narrator.offer([status], 2000)
    narrator.speak_one(2000)
    narrator.offer([status], 2000 + STATUS_AGAIN + 1)
    narrator.speak_one(2000 + STATUS_AGAIN + 1)
    assert len(said) == 3, "the same state with the same numbers is not repeated"
    narrator.offer([], 3000)
    assert not narrator.pending
    last = {"plan": "defense-1-ne", "builders": 1, "placing": 3, "left": 0}
    for i, t in enumerate((4000, 4100, 4200, 4300)):
        narrator.offer([Event("build_round", f"round:{i}", 2, dict(last))], t)
        narrator.speak_one(t)
    assert sum("[build_round]" in line for line in said) == 1, "the same last pieces once per 10 minutes"
    narrator.offer([Event("build_round", "round:9", 2, dict(last))], 4000 + LAST_PIECES_AGAIN + 1)
    narrator.speak_one(4000 + LAST_PIECES_AGAIN + 1)
    assert sum("[build_round]" in line for line in said) == 2
    print(f"ok: detection, {count} lines, HUD, scheduling")


def main():
    args = sys.argv[1:]
    if not args:
        loop()
    elif args[0] == "--dry":
        loop(seconds=float(args[1]) if len(args) > 1 else None, dry=True)
    elif args == ["hud"]:
        loop(speak=False)
    elif args == ["once"]:
        snapshot = Collector().observe(heavy=True)
        if snapshot is None:
            sys.exit("the game does not answer")
        print("\n".join(hud_lines(snapshot)))
        for event in waiting(dict(snapshot, round_age=None)):
            print("waiting:", words.line(event))
    elif args == ["test"]:
        selftest()
    elif args == ["hud-remove"]:
        remove_hud()
        print("HUD sources removed")
    else:
        sys.exit(__doc__)
