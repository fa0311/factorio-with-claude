"""Let ずんだもん tell the viewers what the player and Claude are talking about.

Runs as a long-lived process (tmux window "chatter"). It follows the transcript of the
Claude Code session that drives the game, and every so often hands what was said since the
last time to a model, together with what is going on in the factory right now
(agent/streamfacts.py: research, packs, power, building, fights, camera, what the narrator
just said, and a glossary of internal names); the model answers with one line in
ずんだもん's voice, which goes to the stream through the speech queue (agent/narrator_speech.py).

Only the words of the player and of Claude are read - no tool calls, no tool output, no
thinking - and they are redacted before they leave this process: the contents of secrets/,
IP addresses, e-mail addresses, key-like strings and home paths. The model is told to drop
anything private as well, and say.py redacts once more. The model gets no tools and runs in
an empty directory.

  bin/chatter                  follow the newest transcript
  bin/chatter --dry            print the lines instead of speaking
  bin/chatter try N [MODEL]    offline: line for the last N spoken turns of the transcript (no speech)
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .paths import ROOT, RUNTIME, SECRETS

SESSIONS = Path.home() / ".claude" / "projects" / ("-" + str(ROOT).strip("/").replace("/", "-").replace(".", "-"))
LOG = RUNTIME / "logs" / "chatter.log"
MODEL = "opus"     # 4-6 s a line, a little better worded than sonnet (3 s); sonnet takes over when busy
FALLBACK = "sonnet"
EVERY = 45         # seconds between lines at most
QUIET = 8          # wait until nothing new was said for this long
MAX_CHARS = 4000   # of conversation handed to the model
MAX_LINE = 60      # characters in a spoken line
MEMORY = 10        # own earlier lines shown to the model

CODE = [
    (re.compile(r"```.*?```", re.S), "(コード)"),
    (re.compile(r"`[^`\n]{0,200}`"), lambda m: m[0].strip("`") if len(m[0]) < 30 else "(コード)"),
    (re.compile(r"\b[\w./-]+\.(py|lua|json|md|txt|log|sh)\b"), "(ファイル)"),
]

SYSTEM = """あなたは「ずんだもん」です。YouTube 配信で、AI の Claude が Factorio(工場を自動化してロケットを打ち上げるゲーム)を遊んでいます。配信主と Claude はチャットで相談していますが、視聴者にはそのチャットが見えません。あなたは二人の相談の中身を、視聴者に向けて実況します。

ずんだもんの話し方:
- 一人称は「ボク」。語尾は「〜のだ」「〜なのだ」。明るく、短く、わかりやすく。
- 配信主の発言は「配信主さん」、Claude は「Claude」と呼ぶ。

伝えること(どれか 1 つ):
- いま二人が何を決めたか、Claude がこれから何をするか、それはなぜか。
- 配信主さんの質問や注文と、Claude の答え。

決まり:
- 出力は実況だけ。1〜2 文で合わせて 60 文字以内(目安は 45 文字)。前置き、引用符、絵文字は付けない。
- 数字は 1 つまで。数字の並び、座標、コード、ファイル名、コマンド名、英語の専門用語、内部の名前(iron-2 や defense-1-ne など)は読まない。用語集があれば日本語の言い方にする。
- 「いまの工場」の事実と食い違うことは言わない。ナレーターが言ったばかりのことと、自分の前の実況はくり返さない。
- パスワード、キー、メールアドレス、IP アドレス、パス、URL、人名(Claude と配信主さん以外)は絶対に言わない。伏せ字(***)や(コード)(ファイル)にも触れない。
- 新しく伝えることが無ければ SKIP とだけ出力する。

よい例:
- 配信主さんが「どこで作業しているか見えない」と言ったので、Claude はカメラが現場を追うように直すのだ。
- 襲撃で発電所が止まったから、Claude は石炭の運び役を増やして、まず電気を戻すのだ。
- Claude は次に青パックの工房を建てるのだ。研究がぐっと速くなるからなのだ。
- 配信主さんは早くロケットを飛ばしたいのだ。Claude は寄り道せずに材料の工房を急ぐのだ。
- 北東の巣を部隊がつぶしたのだ。これで襲撃がだいぶ減るはずなのだ。
- Claude はタレットの弾が切れないように、弾を作る組立機を先に建てることにしたのだ。
- 配信主さんが進み具合を聞いたのだ。Claude は残りの段取りを整理しているところなのだ。

だめな例(こう言わない):
- defense-1-ne の残り3個を build.py で再試行するのだ。(内部の名前とファイル名)
- 鉄板151、銅板76、赤27、電力0.0/18.0MWなのだ。(数字の並び)
- Claude が RCON で find_entities_filtered を直したのだ。(コードと英語の専門用語)
- Claude が作業しているのだ。(中身が無い。それなら SKIP)"""


def log(text):
    line = f"{time.strftime('%H:%M:%S')} {text}"
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def redact(text):
    """The one redaction of agent/say.py (secrets, e-mails, paths, links, tokens, addresses)."""
    from . import say
    return say.redact(text, SECRETS)


def plain(text):
    """Conversation text for the model: code blocks and file names out."""
    for pattern, to in CODE:
        text = pattern.sub(to, text)
    return text


def newest():
    """The streamer's main conversation: CHATTER_SESSION (a session id) if set, else the largest
    top-level session file written in the last 30 minutes. Subagents keep theirs in subfolders
    (never read), and a short side session never outgrows the long main one."""
    pinned = os.environ.get("CHATTER_SESSION")
    if pinned:
        path = SESSIONS / f"{pinned}.jsonl"
        return path if path.exists() else None
    now = time.time()
    files = [p for p in SESSIONS.glob("*.jsonl") if now - p.stat().st_mtime < 1800]
    return max(files, key=lambda p: p.stat().st_size) if files else None


def spoken(entry):
    """(speaker, text) for a transcript line that is the player or Claude talking."""
    kind = entry.get("type")
    if kind not in ("user", "assistant") or entry.get("isSidechain") or entry.get("isMeta"):
        return None
    content = entry.get("message", {}).get("content")
    if isinstance(content, str):
        parts = [content]
    else:
        parts = [b.get("text", "") for b in content or [] if b.get("type") == "text"]
    text = "\n".join(p for p in parts if p).strip()
    # Reminders and notifications the harness injects are not the player's words.
    text = re.sub(r"<(system-reminder|task-notification)>.*?</\1>", "", text, flags=re.S).strip()
    if not text or text.startswith(("<", "[SYSTEM", "This session is being continued", "Caveat:")):
        return None
    return ("配信主" if kind == "user" else "Claude"), text


def read_new(path, offset):
    out = []
    with open(path, "rb") as f:
        f.seek(offset)
        while True:
            line = f.readline()
            if not line.endswith(b"\n"):
                break  # a line still being written
            offset = f.tell()
            try:
                said = spoken(json.loads(line))
            except (ValueError, AttributeError):
                said = None
            if said:
                out.append(said)
    return out, offset


def context(dialogue):
    """What is going on in the game, and the glossary entries the dialogue needs."""
    from . import streamfacts
    try:
        facts = streamfacts.text()
        terms = [f"{k} → {v}" for k, v in streamfacts.glossary().items() if k in dialogue and k != v]
    except Exception:  # the facts are a help, never a reason to stay silent
        facts, terms = "(わからない)", []
    out = "いまの工場:\n" + facts
    if terms:
        out += "\n\n用語集(会話に出た内部の名前 → 言い方):\n" + "\n".join(terms[:25])
    return out


def tidy(line):
    """The model's answer as a spoken line, or None to stay quiet."""
    line = line.strip().splitlines()[0].strip() if line.strip() else ""
    line = line.strip("「」\"'` ")
    if not line or "SKIP" in line:
        return None
    if re.search(r"[`{}<>_/\\]|[A-Za-z0-9]+\.[A-Za-z]{2,4}\b|\d+[,、]\s*\d+[,、]\s*\d+", line):
        return None  # code, a file name or a list of numbers slipped through
    if len(line) > MAX_LINE:
        cut = max(line.rfind("。", 0, MAX_LINE), line.rfind("！", 0, MAX_LINE))
        if cut < 20:
            return None  # one long sentence: better nothing than half of it
        line = line[:cut + 1]
    return line


def ask(dialogue, earlier, model=MODEL):
    prompt = (context(dialogue)
              + "\n\nあなたのこれまでの実況(くり返さない):\n" + ("\n".join(earlier[-MEMORY:]) or "(まだ無い)")
              + "\n\n配信主さんと Claude の直近の会話:\n" + dialogue + "\n\n実況を 1 文:")
    with tempfile.TemporaryDirectory() as empty:  # nothing to read there, and no tools to read with
        done = subprocess.run(
            ["claude", "-p", "--model", model, "--fallback-model", FALLBACK, "--tools", "", "--strict-mcp-config", "--no-session-persistence",
             "--disable-slash-commands", "--system-prompt", SYSTEM, prompt],
            capture_output=True, text=True, timeout=120, cwd=empty)
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip()[:200] or "claude failed")
    return done.stdout.strip()


def dialogue_of(pending):
    return "\n".join(f"{who}: {plain(redact(text))}" for who, text in pending)[-MAX_CHARS:]


def speak(line):
    from . import narrator_speech
    narrator_speech.say(line, narrator_speech.CHATTER)


def earlier_lines():
    """The last lines this process said (survives a restart)."""
    out = []
    try:
        for row in LOG.read_text(encoding="utf-8").splitlines()[-200:]:
            m = re.match(r"^\d\d:\d\d:\d\d (.*)$", row)
            if m and not m[1].startswith(("(", "error", "following", "[")):
                out.append(m[1])
    except OSError:
        pass
    return out[-MEMORY:]


def trial(turns, model):
    """Offline: the line the model gives for the last `turns` spoken turns."""
    path = newest()
    said, _ = read_new(path, 0)
    pending = said[-turns:]
    started = time.time()
    raw = ask(dialogue_of(pending), earlier_lines(), model)
    print(f"[{model} {time.time() - started:.0f}s] raw: {raw}\n  -> {tidy(raw)}")


def main():
    args = sys.argv[1:]
    if args[:1] == ["try"]:
        trial(int(args[1]) if len(args) > 1 else 4, args[2] if len(args) > 2 else MODEL)
        return
    dry = "--dry" in args
    path = newest()
    offset = path.stat().st_size if path else 0
    pending, earlier, last_line, last_new = [], earlier_lines(), 0, 0
    log(f"following {path.name if path else 'nothing yet'}")
    while True:
        time.sleep(3)
        try:
            current = newest()
            if current != path:
                path, offset = current, 0 if path is None else current.stat().st_size
                log(f"following {path.name}")
            if not path:
                continue
            fresh, offset = read_new(path, offset)
            if fresh:
                pending += fresh
                last_new = time.time()
            now = time.time()
            if not pending or now - last_line < EVERY or now - last_new < QUIET:
                continue
            dialogue = dialogue_of(pending)
            pending = []
            raw = ask(dialogue, earlier)
            last_line = time.time()
            line = tidy(raw)
            if not line:
                log("(nothing new)" if "SKIP" in raw else f"(dropped: {redact(raw)[:80]})")
                continue
            line = redact(line)
            earlier.append(line)
            log(line)
            if not dry:
                speak(line)
        except Exception as error:  # the model or the stream may be away for a while
            log(f"error: {error}")
            time.sleep(20)
