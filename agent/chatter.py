"""Let ずんだもん tell the viewers what the player and Claude are talking about.

Runs as a long-lived process (tmux window "chatter"). It follows the transcript of the
Claude Code session that drives the game, and every so often hands what was said since the
last time to a small model, which answers with one line in ずんだもん's voice; that line goes
to the stream through say.py (subtitle, voice, game chat).

Only the words of the player and of Claude are read - no tool calls, no tool output, no
thinking - and they are redacted before they leave this process: the contents of secrets/,
IP addresses, e-mail addresses, key-like strings and home paths. The model is told to drop
anything private as well, and say.py redacts once more.

  bin/chatter              follow the newest transcript
  bin/chatter --dry        print the lines instead of speaking
"""
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .paths import ROOT, RUNTIME, SECRETS

SESSIONS = Path.home() / ".claude" / "projects" / ("-" + str(ROOT).strip("/").replace("/", "-").replace(".", "-"))
LOG = RUNTIME / "logs" / "chatter.log"
MODEL = "sonnet"
EVERY = 45        # seconds between lines at most
QUIET = 8         # wait until nothing new was said for this long
MAX_CHARS = 5000  # of conversation handed to the model

PRIVATE = [
    (re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+"), "***"),
    (re.compile(r"\b[0-9a-z]{4}(-[0-9a-z]{4}){3,}\b"), "***"),        # stream keys
    (re.compile(r"(/home/|~/)[^\s`'\")]*"), "(path)"),
    (re.compile(r"\b[A-Za-z0-9_\-]{32,}\b"), "***"),                  # tokens
]

SYSTEM = """あなたは「ずんだもん」です。YouTube で配信中の Factorio を、AI の Claude と配信主が相談しながら進めています。
渡されるのは、その二人の直近の会話です。視聴者に向けて、いま何の話をしていて、何が決まり、Claude が何をしているのかを、ずんだもんの口調(一人称は「ボク」、語尾は「のだ」「なのだ」)で実況してください。

決まり:
- 出力は実況の文だけ。1〜2 文、全角 75 文字以内。前置きや引用符は付けない。
- 配信主の発言は「配信主さん」、Claude は「Claude」と呼ぶ。ほかの人名・アカウント名は出さない。
- パスワード、キー、メールアドレス、IP アドレス、ファイルのパス、URL は絶対に書かない。伏せ字(***)にも触れない。
- コードの細部ではなく、ゲームの中で何が起きるかを伝える。数字は大事なものだけ。
- 前回までの実況と同じ内容は繰り返さない。新しく伝えることが無ければ SKIP とだけ出力する。"""


def log(text):
    line = f"{time.strftime('%H:%M:%S')} {text}"
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def redact(text):
    for path in SECRETS.glob("*"):
        secret = path.read_text().strip()
        if secret:
            text = text.replace(secret, "***")
    text = re.sub(r"\b\d{1,3}(\.\d{1,3}){3}\b", "***", text)
    for pattern, to in PRIVATE:
        text = pattern.sub(to, text)
    return text


def newest():
    files = sorted(SESSIONS.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    return files[-1] if files else None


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


def ask(dialogue, earlier):
    prompt = ("これまでの実況:\n" + ("\n".join(earlier[-6:]) or "(まだ無い)")
              + "\n\n直近の会話:\n" + dialogue + "\n\n実況を 1 つ:")
    with tempfile.TemporaryDirectory() as empty:  # nothing to read there, and no tools to read with
        done = subprocess.run(
            ["claude", "-p", "--model", MODEL, "--tools", "", "--no-session-persistence",
             "--system-prompt", SYSTEM, prompt],
            capture_output=True, text=True, timeout=120, cwd=empty)
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip()[:200] or "claude failed")
    return done.stdout.strip().strip("「」\"")


def main():
    dry = "--dry" in sys.argv
    path = newest()
    offset = path.stat().st_size if path else 0
    pending, earlier, last_line, last_new = [], [], 0, 0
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
            dialogue = "\n".join(f"{who}: {redact(text)}" for who, text in pending)[-MAX_CHARS:]
            pending = []
            line = ask(dialogue, earlier)
            last_line = time.time()
            if not line or "SKIP" in line:
                log("(nothing new)")
                continue
            line = redact(line)[:160]
            earlier.append(line)
            log(line)
            if not dry:
                subprocess.run([str(ROOT / "bin" / "say"), line], capture_output=True, timeout=120)
        except Exception as error:  # the model or the stream may be away for a while
            log(f"error: {error}")
            time.sleep(20)
