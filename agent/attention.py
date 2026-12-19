"""runtime/attention.json: the short list of things only the operator can fix.

Each item names its source (director, watchdog), what is wrong, and the exact command to run.
`bin/status` prints the list. Writers hold a lock, so the director and the watchdog can both
write. An item stays until its writer clears it (the condition went away) or it is a day old.

  attention.note("watchdog", "client", "the client is disconnected", "bin/up")
  attention.clear("watchdog", "client")
"""
import fcntl
import json
import time

from .paths import RUNTIME, write_atomic

FILE = RUNTIME / "attention.json"
LOCK = RUNTIME / "attention.lock"
OLD = 24 * 3600


class _locked:
    def __enter__(self):
        LOCK.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(LOCK, "w")
        fcntl.flock(self.f, fcntl.LOCK_EX)

    def __exit__(self, *exc):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def items():
    try:
        return json.loads(FILE.read_text(encoding="utf-8")).get("items", [])
    except (OSError, ValueError):
        return []


def _save(found):
    now = time.time()
    found = [i for i in found if now - i.get("seen", now) < OLD]
    write_atomic(FILE, json.dumps({"updated": int(now), "items": found}, ensure_ascii=False, indent=1) + "\n")


def note(source, key, text, command="", level="warn"):
    """Add or refresh an item. Returns True when it is new."""
    now = int(time.time())
    with _locked():
        found = items()
        for i in found:
            if i["source"] == source and i["id"] == key:
                changed = i["text"] != text or i.get("command") != command
                i.update(text=text, command=command, level=level, seen=now)
                _save(found)
                return changed and False
        found.append({"source": source, "id": key, "level": level, "since": now, "seen": now,
                      "text": text, "command": command})
        _save(found)
        return True


def clear(source, key=None, prefix=None):
    """Remove one item, the items whose id starts with `prefix`, or all of a source."""
    with _locked():
        found = items()
        keep = [i for i in found if not (i["source"] == source and (
            (key is None and prefix is None) or i["id"] == key or (prefix and i["id"].startswith(prefix))))]
        if len(keep) != len(found):
            _save(keep)
            return True
    return False
