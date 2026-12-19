"""What is going on in the factory right now, in plain Japanese: for the commentators.

  bin/streamfacts          short Japanese text (what agent/chatter.py hands its model)
  bin/streamfacts --json   the same facts as JSON

Costs nothing in the game: it reads files the other processes keep fresh.
  runtime/narrator-facts.json   the narrator's last look (research, packs, power, building, fights)
  runtime/world.db              the director's copy of the map (turrets, radars, evolution)
  runtime/camera-subject.json   what the stream camera shows (agent/cameraman.py)
  runtime/logs/assault.log      the assault team's last fight
  runtime/logs/narration.log    the lines the narrator already said
Every name is turned into the words the narrator uses (narrator_words), never a file name,
plan id or worker name, so a model can read it out without leaking anything.
"""
import json
import re
import sqlite3
import sys
import time

from . import narrator_words as words
from .paths import ROOT, RUNTIME

FACTS = RUNTIME / "narrator-facts.json"
SUBJECT = RUNTIME / "camera-subject.json"
ASSAULT_LOG = RUNTIME / "logs" / "assault.log"
NARRATION = RUNTIME / "logs" / "narration.log"
DB = RUNTIME / "world.db"
QUEUE = ROOT / "config" / "build-queue.json"
MIDDLE = 0.1   # within this share of the factory's radius of its centre: "the middle of the base"
FAR = 0.4      # beyond this share of the radius: "far"
MINOR = 0.001  # items made at less than this share of all items per minute are not mentioned


def where(x, y, centre=None, radius=None):
    """A place in words: direction and rough distance from the middle of the factory, measured
    against its size (agent/extent.py) so the words stay right as it grows."""
    if centre is None or radius is None:
        from . import extent
        e = extent.extent()
        centre, radius = centre or e["centre"], radius or e["radius"]
    dx, dy = x - centre[0], y - centre[1]
    dist = (dx * dx + dy * dy) ** 0.5
    if dist < MIDDLE * radius:
        return "拠点の真ん中"
    ns = "北" if dy < -0.4 * abs(dx) else "南" if dy > 0.4 * abs(dx) else ""
    ew = "東" if dx > 0.4 * abs(dy) else "西" if dx < -0.4 * abs(dy) else ""
    side = ns + ew if ns and ew else ns or ew
    return f"拠点の{side}" + ("の遠く" if dist > FAR * radius else "")


def _ago(seconds):
    if seconds is None:
        return None
    if seconds < 90:
        return "いま"
    if seconds < 3600:
        return f"{int(seconds // 60)}分前"
    return f"{int(seconds // 3600)}時間前"


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _tail(path, n, size=20000):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            end = f.tell()
            f.seek(max(0, end - size))
            return f.read().decode("utf-8", errors="replace").splitlines()[-n:]
    except OSError:
        return []


def _db_facts():
    out = {}
    try:
        db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return out
    try:
        def latest(key):
            row = db.execute("select value from sample where key = ? order by time desc limit 1", (key,)).fetchone()
            return row[0] if row else None
        out["evolution"] = latest("evolution")
        out["turrets"] = db.execute("select count(*) from machine where type in ('ammo-turret', 'electric-turret')").fetchone()[0]
        out["radars"] = db.execute("select count(*) from machine where type = 'radar'").fetchone()[0]
        out["radars_working"] = db.execute("select count(*) from machine where type = 'radar' and status = 'working'").fetchone()[0]
        out["working"] = db.execute("select count(*) from machine where status = 'working'").fetchone()[0]
        out["no_power"] = db.execute("select count(*) from machine where status = 'no_power'").fetchone()[0]
        row = db.execute("select value from meta where key = 'research'").fetchone()
        out["research"] = row[0] if row and row[0] != "-" else None
        out["research_progress"] = latest("research:progress")
        out["flow"] = {k[5:]: v for k, v in db.execute(
            "select key, value from sample where time = (select max(time) from sample) and key like 'made:%'")}
    except sqlite3.Error:
        pass
    finally:
        db.close()
    return out


def assault():
    """The assault team's last result and whether it is out now."""
    lines = _tail(ASSAULT_LOG, 60)
    out = {"active": False, "result": None, "kills": None, "at": None}
    today = time.strftime("%Y-%m-%d ")
    last_at = None
    for line in lines:
        m = re.match(r"^(\d\d:\d\d:\d\d) (.*)$", line)
        if not m:
            continue
        try:
            at = time.mktime(time.strptime(today + m[1], "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            continue
        if at > time.time() + 60:
            at -= 86400  # yesterday's line
        last_at = at
        text = m[2]
        if text.startswith("result: nest cleared"):
            out.update(result="巣をひとつ壊した", at=at)
        elif text.startswith("result: withdrawn"):
            out.update(result="巣の攻略から撤退した", at=at)
        elif text.startswith("kills:"):
            spawners = sum(int(n) for n in re.findall(r"spawner': (\d+)", text))
            out["kills"] = spawners
    if last_at and time.time() - last_at < 120:
        tail = " ".join(lines[-5:])
        out["active"] = any(w in tail for w in ("hp", "dead", "stage", "advance", "walking", "target"))
    return out


def facts():
    """The facts as a dict of Japanese strings and a few numbers."""
    now = time.time()
    snap = _read_json(FACTS)
    fresh = bool(snap) and now - snap.get("time", 0) < 120
    db = _db_facts()
    out = {}

    # Research.
    if fresh and snap.get("research"):
        out["研究"] = f"「{words.tech_name(snap['research']['name'])}」を研究中({int(snap['research']['progress'] * 100)}%)"
    elif db.get("research"):
        out["研究"] = f"「{words.tech_name(db['research'])}」を研究中({int((db.get('research_progress') or 0) * 100)}%)"
    flow = (snap or {}).get("flow") if fresh else db.get("flow") or {}
    flow = flow or {}
    least = MINOR * sum(v for v in flow.values() if isinstance(v, (int, float)))
    packs = [(words.item_name(p), flow.get(p, 0)) for p in words.PACK_COLOURS if flow.get(p, 0) > max(0, least)]
    out["サイエンスパック"] = ("、".join(f"{n}が毎分{v:.0f}個" for n, v in packs) or "いまは作られていない")
    out["板"] = f"鉄板が毎分{flow.get('iron-plate', 0):.0f}枚、銅板が毎分{flow.get('copper-plate', 0):.0f}枚"

    # Power.
    if fresh and snap.get("power"):
        p = snap["power"]
        used, cap = p.get("used", 0) / 1000, p.get("cap", 0) / 1000
        state = "停電中" if cap and used < 0.05 and (snap.get("no_power") or 0) > 5 else \
            "ぎりぎり" if cap and used > 0.9 * cap else "余裕あり"
        out["電気"] = f"{used:.1f}メガワット使用(発電能力{cap:.0f}メガワット、{state})"

    # Building.
    if fresh and snap.get("building"):
        b = snap["building"]
        out["建設中"] = f"{words.plan_name(b['name'])}({where(*b['at'])}、{b['total']}個のうち{b['done']}個)"
        why = words.plan_why(b["name"])
        if why:
            out["建設中"] += " " + why
    if fresh and snap.get("next"):
        out["次の建設"] = "、".join(words.plan_name(n) for n in snap["next"][:3])
    if fresh and snap.get("finished"):
        out["最近完成"] = "、".join(words.plan_name(n) for n in snap["finished"][-3:])

    # Fights.
    turrets = db.get("turrets")
    defence = []
    if turrets is not None:
        defence.append(f"タレット{turrets}基")
    if db.get("radars"):
        defence.append(f"レーダー{db['radars']}基")
    if db.get("evolution") is not None:
        defence.append(f"敵の進化度{db['evolution'] * 100:.1f}%")
    if defence:
        out["防衛"] = "、".join(defence)
    if fresh and snap.get("fight_at"):
        fight = f"最後の戦闘は{_ago(now - snap['fight_at'])}"
        lost = snap.get("lost_recent") or 0
        out["戦闘"] = fight + (f"、設備{lost}個がこわされた" if lost else "")
    a = assault()
    if a["active"]:
        out["攻略部隊"] = "いま巣を攻撃中"
    elif a["result"]:
        out["攻略部隊"] = f"{_ago(now - a['at'])}に{a['result']}"

    # Camera.
    subject = _read_json(SUBJECT)
    if subject and now - subject.get("time", 0) < 120:
        out["画面に映っているもの"] = subject.get("label")

    # Time.
    if fresh and snap.get("played"):
        minutes = int(snap["played"] // 3600)
        out["プレイ時間"] = f"{minutes // 60}時間{minutes % 60}分"

    # What was already said.
    said = []
    for line in _tail(NARRATION, 8):
        m = re.match(r"^\d\d:\d\d:\d\d \[[a-z_]+\] (.*)$", line)
        if m:
            said.append(m[1])
    out["ナレーターが言ったばかりのこと"] = said[-5:]
    return out


def glossary():
    """Internal names that may come up in the conversation, with the words to say instead."""
    names = {}
    for name in _read_json(QUEUE) or []:
        if isinstance(name, str):
            names[name] = words.plan_name(name)
    for path in sorted((ROOT / "plans").glob("*.json")):
        names.setdefault(path.stem, words.plan_name(path.stem))
    for item, ja in words.ITEMS.items():
        names[item] = ja
    names.update({"director": "現場監督のプログラム", "foreman": "現場監督", "crew": "作業員",
                  "builders": "建設チーム", "assault": "巣の攻略部隊", "scout": "偵察", "depot": "資材チェスト",
                  "bus": "メインバス", "plan": "設計図", "evolution": "敵の進化度", "RCON": "ゲームへの命令",
                  "nest": "バイターの巣", "spawner": "巣", "turret": "タレット", "SPM": "毎分のサイエンスパック"})
    return names


def text(f=None):
    f = f or facts()
    out = []
    for key, value in f.items():
        if key == "ナレーターが言ったばかりのこと":
            continue
        out.append(f"- {key}: {value}")
    said = f.get("ナレーターが言ったばかりのこと") or []
    if said:
        out.append("- ナレーターが言ったばかり(くり返さない): " + " / ".join(said))
    return "\n".join(out)


def main():
    if "--json" in sys.argv[1:]:
        print(json.dumps({"facts": facts(), "glossary": glossary()}, ensure_ascii=False, indent=1))
    elif sys.argv[1:] in ([], ["text"]):
        print(text())
    else:
        sys.exit(__doc__)
