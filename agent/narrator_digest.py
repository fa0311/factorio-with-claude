"""The narrator's progress digest and camera hints.

Digest: every DIGEST_EVERY seconds the narrator may say one short line about how the factory
is doing, picked from what the other supervisors keep in runtime/ (census, garrison, assault,
explore, arsenal) and the narrator's own last look. Each source gives at most one fact per
topic; a topic comes back only when its number moved by CHANGE (a share of what was said last
time), the topic that was told longest ago goes first, and the same sentence is never said
twice. Every number is read fresh when the line is made; a file older than FRESH is ignored.

Camera hints: a nest the assault team destroyed (runtime/assault.json "cleared") and the first
roboport that stands are shown for HINT_SECONDS through the bin/look hold (runtime/camera.json,
agent/look.py), which the cameraman obeys. A hint never replaces a hold someone else set, never
cuts away from a fight at our buildings, and comes at most once per HINT_GAP. Finished plans and
attacked outposts are already the cameraman's own subjects (news in narrator-facts.json,
runtime/alerts.json); the digest does not repeat them.

Reads files only. The only game call is the camera move itself (the same one bin/look makes).
"""
import json
import math
import time

from . import narrator_words as words
from .paths import RUNTIME

CENSUS = RUNTIME / "census.json"
GARRISON = RUNTIME / "garrison.json"
ASSAULT = RUNTIME / "assault.json"
EXPLORE = RUNTIME / "explore.json"
ARSENAL = RUNTIME / "arsenal.json"
FACTS = RUNTIME / "narrator-facts.json"
SUBJECT = RUNTIME / "camera-subject.json"

DIGEST_EVERY = 180   # seconds between two digest lines
FRESH = 2 * DIGEST_EVERY  # a source file older than this is not read
RETRY = DIGEST_EVERY / 6  # with nothing new to tell, look again after this long
CHANGE = 0.1         # a topic is news again when its number moved by this share
BLOCKED = 1 / 3      # share of drills standing blocked that is worth telling
HINT_SECONDS = 15    # how long a camera hint holds
HINT_GAP = 4 * HINT_SECONDS  # at least this long between two hints
TOLD_KEEP = 200      # sentences remembered so none is said twice

ORES = [("iron-ore", "鉄"), ("copper-ore", "銅"), ("coal", "石炭"), ("stone", "石"),
        ("uranium-ore", "ウラン"), ("crude-oil", "油田")]


# --- reading -------------------------------------------------------------------------------

def _read(path, now):
    """The JSON in path, or None when it is missing, broken or older than FRESH."""
    try:
        if now - path.stat().st_mtime > FRESH:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def about(value):
    """A rate for speech: two significant digits, with 約 when rounded."""
    value = float(value)
    if value < 100:
        return f"{value:.0f}"
    digits = 10 ** (len(str(int(value))) - 2)
    rounded = int(round(value / digits) * digits)
    return f"約{rounded}" if rounded != int(value) else f"{rounded}"


def _count(rows, status):
    return sum(r.get(status, 0) for r in rows if isinstance(r, dict))


# --- facts: (topic, value, text); value is the number CHANGE is measured on ------------------

def census_facts(c):
    out = []
    if not c:
        return out
    drills = [d for d in c.get("drills") or [] if isinstance(d, dict) and d.get("ore") != "crude-oil"]
    total = sum(v for d in drills for k, v in d.items() if isinstance(v, int))
    iron = [d for d in drills if d.get("ore") == "iron-ore" and d.get("working")]
    working = _count(iron, "working")
    regions = len({d.get("region") for d in iron})
    ore = ((c.get("stats") or {}).get("iron-ore") or {}).get("made") or 0
    if working and ore:
        out.append(("mines", working, f"鉄の採掘機{working}台が{regions}か所の鉱山で動いていて、"
                                       f"鉄鉱石を毎分{about(ore)}個掘っているのだ。"))
    blocked = _count(drills, "waiting_for_space_in_destination")
    if total and blocked / total >= BLOCKED:
        out.append(("mines_blocked", blocked, f"採掘機{total}台のうち{blocked}台は、鉱石の行き先が詰まって止まっているのだ。"
                                              "運び出しが追いつけば、もっと掘れるのだ。"))
    furnaces = _count(c.get("furnaces") or [], "working")
    stats = c.get("stats") or {}
    iron = (stats.get("iron-plate") or {}).get("made") or 0
    copper = (stats.get("copper-plate") or {}).get("made") or 0
    if furnaces and iron:
        out.append(("plates", iron, f"炉が{furnaces}基動いていて、この10分の平均で鉄板が毎分{about(iron)}枚、"
                                    f"銅板が毎分{about(copper)}枚できているのだ。"))
    steel = (stats.get("steel-plate") or {}).get("made") or 0
    if steel:
        out.append(("steel", steel, f"鋼材は毎分{about(steel)}枚なのだ。ロボットやロケットにたくさんいるのだ。"))
    return out


def garrison_facts(g):
    if not g:
        return []
    s = g.get("summary") or {}
    fighters = sum(1 for f in (g.get("fighters") or {}).values() if isinstance(f, dict) and f.get("seen"))
    posts = s.get("posts_manned") or 0
    if not fighters or not posts:
        return []
    kills = s.get("kills") or 0
    text = f"常備軍{fighters}人が{posts}か所の持ち場について、工場を守っているのだ。"
    if kills:
        text += f"タレットと合わせて、もう敵を{kills}体倒したのだ。"
    return [("garrison", fighters + kills, text)]


def assault_facts(a):
    if not a:
        return []
    out = []
    cleared = len(a.get("cleared") or [])
    history = a.get("history") or []
    standing = history[-1][1] if history and isinstance(history[-1], list) and len(history[-1]) > 1 else None
    members = len(a.get("workers") or {})
    waves = a.get("waves") or {}
    if cleared:
        text = f"攻略部隊はこれまでに巣を{cleared}個つぶしたのだ。"
        if standing:
            text += f"地図に見えている巣は、あと{standing}個なのだ。"
        out.append(("assault_cleared", cleared, text))
    if members and waves:
        out.append(("assault_muster", members, f"巣の攻略部隊{members}人が{len(waves)}方面に分かれて、"
                                               "弾をそろえて出発を待っているのだ。"
                    if all((w or {}).get("phase") == "muster" for w in waves.values()) else
                    f"巣の攻略部隊{members}人が{len(waves)}方面で動いているのだ。"))
    return out


def explore_facts(e):
    if not e:
        return []
    counts = ((e.get("now") or {}).get("counts")) or {}
    found = [(ja, counts.get(ore) or 0) for ore, ja in ORES if counts.get(ore)]
    if not found:
        return []
    total = sum(n for _, n in found)
    listing = "、".join(f"{ja}{n}か所" for ja, n in found)
    return [("explore", total, f"偵察で地図にのった鉱床は、{listing}なのだ。")]


def arsenal_facts(a):
    if not a:
        return []
    made = (a.get("made") or {}).get("firearm-magazine") or 0
    crew = len(a.get("crew") or {})
    if not made or not crew:
        return []
    return [("arsenal", made, f"弾薬係{crew}人が、これまでに弾倉を{made}個作ってタレットと部隊に配ったのだ。")]


def look_facts(f, now):
    """From the narrator's own last look (narrator-facts.json): science and power."""
    if not f or now - (f.get("time") or 0) > FRESH:
        return []
    out = []
    flow = f.get("flow") or {}
    packs = sum(flow.get(p, 0) for p in words.PACK_COLOURS)
    if packs:
        out.append(("science", packs, f"研究所にはサイエンスパックが毎分{about(packs)}個届いているのだ。"))
    p = f.get("power") or {}
    used, cap = (p.get("used") or 0) / 1000, (p.get("cap") or 0) / 1000
    if used and cap:
        out.append(("power", used, f"電気は{used:.0f}メガワット使っていて、発電能力{cap:.0f}メガワットの"
                                   f"{used / cap * 100:.0f}%なのだ。"))
    return out


def facts(now=None, snapshot=None):
    """Every fact the digest could say now: [(topic, value, text)]."""
    now = now or time.time()
    out = (census_facts(_read(CENSUS, now)) + garrison_facts(_read(GARRISON, now)) +
           assault_facts(_read(ASSAULT, now)) + explore_facts(_read(EXPLORE, now)) +
           arsenal_facts(_read(ARSENAL, now)) + look_facts(_read(FACTS, now), now))
    made = (snapshot or {}).get("made") or {}
    robots = made.get("construction-robot") or 0
    if robots:
        out.append(("robots", robots, f"建設ロボットはもう{int(robots)}台作ったのだ。"
                                      "これからは空を飛んで建ててくれるのだ。"))
    return out


# --- choosing --------------------------------------------------------------------------------

def news(value, last):
    """Whether value is worth telling again after `last` was told (None: never told)."""
    if last is None:
        return True
    if not last:
        return bool(value)
    return abs(value - last) >= CHANGE * abs(last)


def pick(found, memory):
    """The fact to say: news only, the topic told longest ago first. memory: {"topics": {topic:
    [time, value]}, "told": [sentence, ...]}. Returns (topic, value, text) or None."""
    topics, told = memory.get("topics") or {}, set(memory.get("told") or [])
    ready = [f for f in found if f[2] not in told and news(f[1], (topics.get(f[0]) or [None, None])[1])]
    if not ready:
        return None
    return min(ready, key=lambda f: (topics.get(f[0]) or [0])[0])


def mark(memory, topic, value, text, now):
    memory.setdefault("topics", {})[topic] = [now, value]
    told = memory.setdefault("told", [])
    told.append(text)
    del told[:-TOLD_KEEP]


# --- camera hints ----------------------------------------------------------------------------

def new_clears(assault, memory):
    """Nests cleared since the last call: [(x, y)]. The first call only takes the count."""
    cleared = [c for c in (assault or {}).get("cleared") or [] if isinstance(c, dict)]
    seen = memory.get("cleared_seen")
    memory["cleared_seen"] = len(cleared)
    if seen is None or len(cleared) <= seen:
        return []
    return [(c["x"], c["y"]) for c in cleared[seen:] if "x" in c and "y" in c]


def roboport_spots(plans):
    """{(x, y)} of every roboport in the plans: {name: {item: [x, y, x, y, ...]}}."""
    spots = set()
    for items in plans.values():
        flat = (items or {}).get("roboport") or []
        spots.update(zip(flat[0::2], flat[1::2]))
    return spots


def hint_blocked(now, hold, subject):
    """Why a camera hint must not be given now (None: free). hold: runtime/camera.json,
    subject: runtime/camera-subject.json."""
    if hold and now < hold.get("until", 0) and hold.get("by") != "narrator":
        return "someone else holds the camera"
    if subject and subject.get("kind") == "fight" and now - subject.get("time", 0) < HINT_SECONDS:
        return "a fight at our buildings is on screen"
    return None


def hint(x, y, label, now=None, seconds=HINT_SECONDS, memory=None, move=None):
    """Point the stream camera at (x, y) for `seconds` with a HUD label, through the bin/look hold.
    Returns True when the camera moved."""
    from . import look
    now = now or time.time()
    memory = memory if memory is not None else {}
    if now - memory.get("hint_at", 0) < HINT_GAP:
        return False
    try:
        hold = json.loads(look.HOLD.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        hold = None
    try:
        subject = json.loads(SUBJECT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        subject = None
    if hint_blocked(now, hold, subject):
        return False
    from .say import redact
    from .cameraman import zoom_for
    zoom = zoom_for(40, 24)
    from .cameraman import fit
    framed = fit(x, y, zoom)
    if framed is None:
        return False  # out of radar range: the stream would show only the map's old picture
    if framed[3] in ("zoom", "shift"):
        x, y, zoom = framed[0], framed[1], framed[2]
    record = {"x": x, "y": y, "zoom": zoom, "until": now + seconds, "label": redact(label), "by": "narrator"}
    try:
        tmp = look.HOLD.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        tmp.replace(look.HOLD)
        if move:
            move(x, y, zoom)
        else:
            from . import crew
            crew.call("look", look.STREAMER, round(x, 1), round(y, 1), zoom, 150, module="camera")
    except Exception:
        return False
    memory["hint_at"] = now
    return True


def where(x, y):
    from .streamfacts import where as w
    return w(x, y)


def nearest(spots, x, y):
    return min(spots, key=lambda p: math.dist(p, (x, y))) if spots else None
