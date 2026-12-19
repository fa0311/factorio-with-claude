"""Show what Claude is thinking: on the stream overlay and in the in-game chat.

  bin/say 鉄鉱石の採掘ラインを作ります   show a message
  bin/say --clear                       blank the panel
"""
import os
import re
import sys
import unicodedata

from . import rcon
from .paths import OVERLAY, SECRETS

PREFIX = "Claude ▶ "
MAX_WIDTH = 76  # in half-width columns; a full-width character counts as 2
MAX_LINES = 3  # bin/stream draws one text box per line file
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
    """Write one file per line; ffmpeg re-reads them every frame, so replace atomically."""
    OVERLAY.mkdir(parents=True, exist_ok=True)
    for i in range(MAX_LINES):
        target = OVERLAY / f"line{i + 1}.txt"
        tmp = target.with_suffix(".tmp")
        tmp.write_text(lines[i] if i < len(lines) else "", encoding="utf-8")
        os.replace(tmp, target)


def redact(message):
    """The stream is public: never show secrets or network addresses on it."""
    for path in SECRETS.glob("*"):
        secret = path.read_text().strip()
        if secret:
            message = message.replace(secret, "***")
    return re.sub(r"\b\d{1,3}(\.\d{1,3}){3}\b", "***", message)


def say(message):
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
        write_overlay([PREFIX + "…"])
    else:
        say(" ".join(args).strip())
