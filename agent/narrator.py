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
import sys
import time
import unicodedata

from . import narrator_words as words
from . import rcon
from .narrator_events import PACKS, STATUS, Event, building, detect, parse_log, waiting
from .paths import LUA, OVERLAY, ROOT, RUNTIME

QUEUE = ROOT / "config" / "build-queue.json"
DIRECTOR_LOG = RUNTIME / "logs" / "director.log"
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
COOLDOWN = {"build_round": 240, "waiting": 180, "plan_progress": 120, "spm_record": 300}  # per kind
YIELD = 30            # stay quiet this long after someone else used bin/say
DOWN_AFTER = 60       # seconds without an answer before saying so

# The HUD: a narrow column left of the thought panel (which starts at x=286).
HUD_PANEL, HUD_TEXT = "HUD panel", "HUD text"
HUD_X, HUD_Y, HUD_W, HUD_PAD, HUD_FONT, HUD_LINE_H = 12, 46, 268, 10, 18, 26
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
        self.log_at = None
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

    def log_lines(self):
        """Lines the director wrote since the last call (none on the first)."""
        try:
            size = DIRECTOR_LOG.stat().st_size
            if self.log_at is None or size < self.log_at:
                self.log_at = size
                return []
            with open(DIRECTOR_LOG, encoding="utf-8", errors="replace") as f:
                f.seek(self.log_at)
                text = f.read()
            keep = text.rfind("\n") + 1  # a half-written line waits for the next call
            self.log_at += len(text[:keep].encode("utf-8"))
            return text[:keep].splitlines()
        except OSError:
            return []

    def observe(self, heavy=True, now=None):
        now = now or time.time()
        queue = self._queue()
        check = {}
        if heavy:
            for name in queue:
                entities, known = self._plan(name), self.progress.get(name)
                stands = known and known["done"] >= known["total"]
                if entities and (not known or not stands or now - known["at"] > 600):
                    check[name] = entities
        arg = json.dumps({"heavy": heavy, "plans": check}, separators=(",", ":"))
        code = f"local ARG = helpers.json_to_table([==[{arg}]==])\n" + (LUA / "observe" / "narrator.lua").read_text()
        try:
            raw = json.loads(rcon.lua(code, timeout=8))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        for name, result in _dict(raw.get("plans")).items():
            self.progress[name] = {"done": result["done"], "total": result["total"], "at": now}
        if heavy:
            self.carried = {"status": _dict(raw.get("status")), "cap": raw.get("cap") or 0}
        power = _dict(raw.get("power"))
        counters = (_dict(raw.get("kills")), _dict(raw.get("losses")))
        if counters != self.counters:
            self.counters, self.moved = counters, now
        return {
            "played": raw.get("played") or 0,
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
        }


# --- the HUD ------------------------------------------------------------------------------

def _width(text):
    return sum(2 if unicodedata.east_asian_width(ch) in "WFA" else 1 for ch in text)


def fit(text, columns=HUD_COLUMNS):
    if _width(text) <= columns:
        return text
    while text and _width(text) > columns - 1:
        text = text[:-1]
    return text + "…"


def _played(ticks):
    minutes = int(ticks // 3600)
    return f"{minutes // 60}時間{minutes % 60:02d}分" if minutes >= 60 else f"{minutes}分"


def hud_lines(snapshot, fresh=True):
    """The HUD text for a snapshot (pure). Always six lines so the panel keeps its size."""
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
    line4 = f"電力 {power.get('used', 0) / 1000:.1f} / {power.get('cap', 0) / 1000:.1f} MW"
    plan = building(snapshot)
    if plan:
        count = f" {plan['done']}/{plan['total']}"
        line5 = "建設 " + fit(words.plan_name(plan["name"]), HUD_COLUMNS - 5 - len(count)) + count
    else:
        line5 = "建設 すべて完了" if snapshot.get("plans") else "建設 予定なし"
    line6 = "時間 " + _played(snapshot.get("played") or 0) if fresh else "サーバー応答待ち…"
    return [fit(line) for line in (line1, line2, line3, line4, line5, line6)]


def write_hud(lines):
    OVERLAY.mkdir(parents=True, exist_ok=True)
    tmp = HUD_FILE.with_suffix(".tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    os.replace(tmp, HUD_FILE)


def ensure_hud(lines=6):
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
        self.last_line = 0.0
        self.last_observe = self.last_heavy = self.last_obs_check = self.last_save = 0.0
        self.own_overlay = 0.0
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
        if len(self.spoken) > 600:
            newest = sorted(self.spoken.items(), key=lambda kv: kv[1][0])[-400:]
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
        snapshot = self.collector.observe(heavy, now)
        if snapshot is None:
            self.silent_since = self.silent_since or now
            if self.prev:
                self._show(hud_lines(self.prev, fresh=False), now)
            if not self.told_down and now - self.silent_since >= DOWN_AFTER and self.prev:
                self.told_down = True
                self._say(words.LINK_DOWN, "link", now)
            return
        if heavy:
            self.last_heavy = now
        if self.told_down:
            self._say(words.LINK_UP, "link", now)
        self.silent_since, self.told_down = None, False

        log = parse_log(self.collector.log_lines())
        for entry in log:
            if entry["type"] == "round":
                self.collector.last_round, self.collector.active = now, entry["plan"]
                snapshot.update(round_age=0, active=entry["plan"])
        events, self.mem = detect(self.prev, snapshot, self.mem, log=log, notable=words.NOTABLE)
        self.prev = snapshot
        self.offer(events, now)
        self._show(hud_lines(snapshot), now)
        self.speak_one(now)
        if now - self.last_save > 60:
            self._save(now)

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

    def speak_one(self, now):
        for key in [k for k, (e, born) in self.pending.items() if e.prio != STATUS and now - born > e.ttl]:
            del self.pending[key]
        if not self.speaking or now - self.last_line < MIN_GAP or self._someone_else_spoke(now):
            return
        for key, (event, born) in sorted(self.pending.items(), key=lambda kv: (kv[1][0].prio, kv[1][1])):
            final = event.kind == "build_round" and event.data.get("left") == 0
            if not final and now - self.kind_at.get(event.kind, 0) < COOLDOWN.get(event.kind, 0):
                continue
            if event.prio == STATUS and now - self.last_line < STATUS_GAP:
                continue
            if event.kind == "build_round":
                event.data["first"] = event.data["plan"] not in self.explained
            text = words.line(event, self.variant)
            del self.pending[key]
            self.spoken[key] = [now, _plain(event.sig)]
            self.kind_at[event.kind] = now
            if event.kind == "build_round" and event.data["first"]:
                self.explained.append(event.data["plan"])
            if event.kind == "plan_done":  # older news about a finished plan is stale
                for other in [k for k, (e, _) in self.pending.items() if e.data.get("plan") == event.data["plan"]]:
                    del self.pending[other]
            self._say(text, event.kind, now)
            self._save(now)
            return

    # output

    def _someone_else_spoke(self, now):
        if self.dry:
            return False
        try:
            mtime = THOUGHT.stat().st_mtime
        except OSError:
            return False
        return abs(mtime - self.own_overlay) > 2 and now - mtime < YIELD

    def _say(self, text, kind, now):
        self.last_line = now
        self._log(f"[{kind}] {text}")
        if self.dry:
            return
        try:
            from . import say

            say.say(text)
        except Exception as error:  # OBS, the voice engine or the server may be down
            self._log(f"could not say it: {type(error).__name__}")
        try:
            self.own_overlay = THOUGHT.stat().st_mtime
        except OSError:
            pass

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
    assert set(step(plans=[{"name": "factory", "done": 1066, "total": 1066}])[0]) == {"plan_done"}
    assert step(plans=[{"name": "factory", "done": 540, "total": 1066}])[0]["plan_progress"].data["percent"] == 50
    assert step(plans=[{"name": "factory", "done": 1200, "total": 1200}])[0] == {}, "a regenerated plan"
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
           "18:55:01 enemies near: 3 at 40,-80, 2 at 44,-82", "18:55:02 enemies near: 3 at 40,-80"]
    found, _ = step(log=log)
    assert found["build_round"].data["placing"] == 40 and found["build_round"].data["done"] == 500
    assert found["enemies_near"].data["count"] == 5 and len(found) == 2
    causes = [e.data["cause"] for e in waiting(dict(
        base, round_age=300, research=None, queue=[], power={"used": 8800, "cap": 9000},
        status={"lab": {"missing_science_packs": 6, "no_power": 2},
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
        Event("spm_record", "k", 2, {"spm": 22.5}), Event("first_product", "k", 2, {"item": "engine-unit"}),
        Event("attack", "k", 1, {"kills": 4, "buildings": 0, "workers": 0}),
        Event("attack", "k", 1, {"kills": 4, "buildings": 2, "workers": 1}),
        Event("attack", "k", 1, {"kills": 3, "buildings": 0, "workers": 1}),
        Event("attack", "k", 1, {"kills": 0, "buildings": 0, "workers": 2}),
        Event("enemies_near", "k", 0, {"count": 5}), Event("hour", "k", 3, {"hours": 2, "researched": 12}),
    ] + waiting(dict(base, round_age=300, research=None, queue=[], power={"used": 8800, "cap": 9000},
                     status={"lab": {"missing_science_packs": 6, "no_power": 2},
                             "assembling-machine-1": {"item_ingredient_shortage": 22},
                             "electric-mining-drill": {"waiting_for_space_in_destination": 17}}))
    count = 0
    for event in samples:
        for text in words.TEMPLATES[event.kind](event.data):
            count += 1
            assert text.rstrip("！。…").endswith("のだ"), text
            assert _width(text) <= 3 * 76 - 12, text
            assert not any(bad in text for bad in ("/", "\\", "@", "None", "{", "}")), text
            print(f"  {event.kind:17} {text}")
    for line in hud_lines(base) + hud_lines(dict(base, research=None, plans=[]), fresh=False):
        assert _width(line) <= HUD_COLUMNS, line
    print("\n".join(hud_lines(base)))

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
