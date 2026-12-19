"""Show and speak what Claude is thinking: stream overlay, Zundamon voice, in-game chat.

  bin/say 鉄鉱石の採掘ラインを作ります   show a message
  bin/say --clear                       hide the panel
"""
import os
import re
import sys
import unicodedata

from . import rcon
from .paths import OVERLAY, SECRETS

PREFIX = "Claude ▶ "
MAX_WIDTH = 76  # in half-width columns; a full-width character counts as 2
MAX_LINES = 3
NO_LINE_START = "。、」）!?！？…"


def _width(ch):
    return 2 if unicodedata.east_asian_width(ch) in "WFA" else 1


def wrap(text):
    lines, line, used = [], "", 0
    for ch in text:
        # Closing punctuation may overhang rather than start a line.
        overflow = used + _width(ch) > MAX_WIDTH and ch not in NO_LINE_START
        if ch == "\n" or overflow:
            lines.append(line)
            line, used = "", 0
            if ch == "\n":
                continue
        line += ch
        used += _width(ch)
    lines.append(line)
    if len(lines) > MAX_LINES:
        lines = lines[:MAX_LINES]
        lines[-1] = lines[-1][:-1] + "…"
    return lines


def write_overlay(lines):
    """Update the text file OBS shows, then fit (or hide) the panel behind it."""
    OVERLAY.mkdir(parents=True, exist_ok=True)
    target = OVERLAY / "thought.txt"
    tmp = target.with_suffix(".tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    os.replace(tmp, target)
    try:
        from . import obs

        obs.show_thought(lines)
    except Exception:
        pass  # OBS is not running; the text file is still up to date


def redact(message):
    """The stream is public: never show secrets or network addresses on it."""
    for path in SECRETS.glob("*"):
        secret = path.read_text().strip()
        if secret:
            message = message.replace(secret, "***")
    return re.sub(r"\b\d{1,3}(\.\d{1,3}){3}\b", "***", message)


def say(message, prio=None):
    """Queue the line in the one speech queue (agent/narrator_speech.py): it is shown and spoken
    when its turn comes, never over another line. bin/say lines go before chatter and narration."""
    from . import narrator_speech

    narrator_speech.say(redact(message), narrator_speech.MANUAL if prio is None else prio)


def show(message):
    """The subtitle and the game chat for a line being spoken now (the speech queue calls this)."""
    message = redact(message)
    write_overlay(wrap(PREFIX + message))
    escaped = message.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    try:
        rcon.lua(f'game.print("[color=1,0.6,0.2]Claude[/color] {escaped}")')
    except OSError:
        pass  # the server is not running; the overlay still updates


def main():
    args = sys.argv[1:]
    if not args:
        sys.exit(__doc__)
    if args == ["--clear"]:
        write_overlay([])
    else:
        say(" ".join(args).strip())
