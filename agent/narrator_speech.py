"""One voice on the stream: every spoken line (narrator, chatter, bin/say) goes through this queue.

  say(text, prio)   put a line in the queue and return at once; a detached player speaks it
  python -m agent.narrator_speech drain    the player (started by say(); exits when the queue is empty)
  python -m agent.narrator_speech status   what is waiting

A line is a small JSON file in runtime/speech/. Whoever holds runtime/speech/player.lock plays
the queue, one line at a time and never two at once: the most urgent first, then the oldest.
Each priority has a shelf life; a line that waited longer is dropped unsaid (routine narration
goes stale quickly, an alert a little later, a line typed by hand lasts longest). Routine lines
never pile up: a new one replaces the one still waiting.

Playing a line: the subtitle panel and the game chat change when its voice starts, and the next
line starts only after the voice ended (or, with no voice engine, after the time it would take).
"""
import fcntl
import json
import os
import subprocess
import sys
import time

from .paths import ROOT, RUNTIME

DIR = RUNTIME / "speech"
LOCK = DIR / "player.lock"
NOW = DIR / "now.json"   # the line being played: {"text", "prio", "until"}
LAST = DIR / "last.json"  # when each priority last started a line: {"0": time, ...}

ALERT, MANUAL, CHATTER, ROUTINE = 0, 1, 2, 3
NAMES = {ALERT: "alert", MANUAL: "manual", CHATTER: "chatter", ROUTINE: "routine"}
SHELF = {ALERT: 90, MANUAL: 300, CHATTER: 60, ROUTINE: 45}   # seconds a line may wait
GAP = 0.8                                                    # silence between two lines


def _tickets():
    out = []
    for path in DIR.glob("*.line"):
        try:
            out.append((json.loads(path.read_text(encoding="utf-8")), path))
        except (OSError, ValueError):
            pass
    return sorted(out, key=lambda t: (t[0]["prio"], t[0]["at"]))


def enqueue(text, prio=MANUAL, now=None):
    """Write the ticket; returns its path (None when the line was refused)."""
    now = now or time.time()
    DIR.mkdir(parents=True, exist_ok=True)
    if prio == ROUTINE:
        for ticket, path in _tickets():
            if ticket["prio"] == ROUTINE:
                path.unlink(missing_ok=True)  # the newer routine line replaces it
    path = DIR / f"{prio}-{now:.3f}-{os.getpid()}.line"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"text": text, "prio": prio, "at": now}, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    return path


def busy(now=None):
    """(seconds the current line still plays, number of lines waiting)."""
    now = now or time.time()
    try:
        until = json.loads(NOW.read_text(encoding="utf-8")).get("until", 0)
    except (OSError, ValueError):
        until = 0
    return max(0.0, until - now), len(list(DIR.glob("*.line")))


def say(text, prio=MANUAL):
    """Queue a line (already redacted by the caller or not: it is redacted again when played)
    and make sure a player runs. Never blocks, never raises."""
    try:
        enqueue(text, prio)
        python = ROOT / "runtime" / "venv" / "bin" / "python"  # OBS's client lives in the venv
        subprocess.Popen([str(python if python.exists() else sys.executable), "-m", "agent.narrator_speech", "drain"], cwd=str(ROOT),
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except OSError:
        pass


def _seconds(text):
    """How long a line takes to say, when the voice engine cannot tell."""
    return 1.5 + 0.13 * len(text)


def last_started(prio):
    try:
        return json.loads(LAST.read_text(encoding="utf-8")).get(str(prio), 0)
    except (OSError, ValueError):
        return 0


def _started(prio, at):
    try:
        last = json.loads(LAST.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        last = {}
    last[str(prio)] = at
    try:
        tmp = LAST.with_suffix(".tmp")
        tmp.write_text(json.dumps(last), encoding="utf-8")
        os.replace(tmp, LAST)
    except OSError:
        pass


def play(text, prio=MANUAL):
    """Show and speak one line; returns when the voice ended."""
    from . import say as subtitle
    text = subtitle.redact(text)
    started = time.time()
    _started(prio, started)
    _write_now(text, started + _seconds(text))
    subtitle.show(text)
    try:
        from . import voice
        if voice.running():
            voice.speak(text)  # synthesis and playback; waits until the line was heard
            return
    except Exception:
        pass
    time.sleep(max(0.0, started + _seconds(text) - time.time()))


def _write_now(text, until):
    try:
        tmp = NOW.with_suffix(".tmp")
        tmp.write_text(json.dumps({"text": text, "until": until}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, NOW)
    except OSError:
        pass


def next_ticket(now=None):
    """The ticket to play now, dropping the stale ones. (ticket, path) or None."""
    now = now or time.time()
    for ticket, path in _tickets():
        if now - ticket["at"] > SHELF.get(ticket["prio"], 60):
            path.unlink(missing_ok=True)
            _log(f"dropped stale {NAMES.get(ticket['prio'])}: {ticket['text'][:40]}")
            continue
        return ticket, path
    return None


def drain():
    DIR.mkdir(parents=True, exist_ok=True)
    while True:
        with open(LOCK, "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return  # another player is at it; it will see our line
            while True:
                found = next_ticket()
                if not found:
                    break
                ticket, path = found
                path.unlink(missing_ok=True)
                try:
                    play(ticket["text"], ticket["prio"])
                except Exception as error:
                    _log(f"could not play: {type(error).__name__}: {error}")
                _write_now("", 0)
                time.sleep(GAP)
        # A line may have arrived between the last look and the unlock: look once more.
        if not list(DIR.glob("*.line")):
            return


def _log(message):
    try:
        with open(RUNTIME / "logs" / "speech.log", "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {message}\n")
    except OSError:
        pass


def selftest():
    """The queue order and the shelf life, on a scratch directory."""
    import tempfile
    from pathlib import Path
    global DIR, NOW, _log
    saved = DIR, NOW, _log
    _log = lambda message: None
    with tempfile.TemporaryDirectory() as scratch:
        DIR, NOW = Path(scratch), Path(scratch) / "now.json"
        try:
            enqueue("routine 1", ROUTINE, now=100)
            enqueue("routine 2", ROUTINE, now=101)
            enqueue("chat", CHATTER, now=102)
            enqueue("manual", MANUAL, now=103)
            enqueue("alert", ALERT, now=104)
            assert busy(105)[1] == 4, "the older routine line was replaced"
            order = []
            while True:
                found = next_ticket(now=110)
                if not found:
                    break
                order.append(found[0]["text"])
                found[1].unlink()
            assert order == ["alert", "manual", "chat", "routine 2"], order
            enqueue("old routine", ROUTINE, now=100)
            enqueue("old manual", MANUAL, now=100)
            assert next_ticket(now=100 + SHELF[ROUTINE] + 1)[0]["text"] == "old manual"
            next_ticket(now=100 + SHELF[ROUTINE] + 1)[1].unlink()
            assert next_ticket(now=200) is None, "the stale routine line was dropped"
        finally:
            DIR, NOW, _log = saved
    print("ok: speech queue order, replacement, shelf life")


def main():
    args = sys.argv[1:]
    if args == ["drain"]:
        drain()
    elif args == ["status"]:
        left, waiting = busy()
        print(f"playing for {left:.0f} s more, {waiting} waiting")
        for ticket, _ in _tickets():
            print(f"  {NAMES.get(ticket['prio'])}: {ticket['text']}")
    elif args == ["test"]:
        selftest()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
