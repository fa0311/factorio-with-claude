"""Command the crew: server-side characters driven by lua/modules/crew.lua.

  bin/crew load                      (re)load the crew module into the running game
  bin/crew spawn NAME X Y            add a worker
  bin/crew adopt NAME PLAYER         drive a connected player's character as a worker
  bin/crew rename OLD NEW
  bin/crew dismiss NAME
  bin/crew order NAME '[{"type":"walk","x":1,"y":2}, ...]'   append commands
  bin/crew job NAME '[...]'           same, but repeat the commands forever
  bin/crew follow NAME LEADER
  bin/crew status
  bin/crew wait [NAME ...]           block until the named (or all) workers are idle
"""
import json
import sys
import time

from . import rcon
from .paths import LUA

CHUNK = 3000  # RCON packets are small


def _lua_value(value):
    if value is None:
        return "nil"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, (dict, list)):
        value = json.dumps(value)
    # A long bracket drops one leading newline, so always give it one to drop.
    return f"[==[\n{value}]==]"


def load(name="crew"):
    source = (LUA / "modules" / f"{name}.lua").read_text()
    for i in range(0, len(source), CHUNK):
        out = rcon.lua(f'remote.call("claude", "append", "{name}", {_lua_value(source[i:i + CHUNK])})')
        if out.strip():
            raise RuntimeError(out)
    out = rcon.lua(f'remote.call("claude", "commit", "{name}")')
    if out.strip():
        raise RuntimeError(out)


def call(fn, *args, module="crew"):
    packed = "".join(", " + _lua_value(a) for a in args)
    return rcon.lua(f'rcon.print(remote.call("claude", "call", "{module}", "{fn}"{packed}))').strip()


def spawn(name, x, y, color=None):
    return rcon.lua(
        f'rcon.print(remote.call("claude", "call", "crew", "spawn", "{name}", {x}, {y}, '
        f'{"nil" if color is None else "{%s, %s, %s}" % tuple(color)}))').strip()


def order(name, commands, replace=False, loop=False):
    """Queue commands. With loop=True they become the worker's standing job (loop="next": from
    the end of the pass in hand, when the worker already holds a job). Walk legs that
    pass a nest get waypoints round it (agent/safepath.py; the first leg is the worker's own)."""
    from . import safepath
    return call("order", name, safepath.walks(commands, None), replace, loop)


def status():
    return json.loads(call("status") or "{}")


def wait(names=None, timeout=600):
    """Block until the workers are idle. Returns the final status."""
    deadline = time.time() + timeout
    while True:
        current = status()
        watched = [current[n] for n in (names or current) if n in current]
        if all(not w.get("doing") and not w["queued"] for w in watched) or time.time() > deadline:
            return current
        time.sleep(0.5)


def main():
    args = sys.argv[1:]
    cmd, rest = (args[0], args[1:]) if args else ("", [])
    if cmd == "load":
        load(*rest[:1])
        print("loaded")
    elif cmd == "spawn":
        print(spawn(rest[0], float(rest[1]), float(rest[2])))
    elif cmd == "adopt":
        print(call("adopt", rest[0], rest[1]))
    elif cmd == "rename":
        print(call("rename", rest[0], rest[1]))
    elif cmd == "dismiss":
        print(call("dismiss", rest[0]))
    elif cmd == "order":
        print(order(rest[0], json.loads(rest[1])))
    elif cmd == "job":
        print(order(rest[0], json.loads(rest[1]), loop=True))
    elif cmd == "follow":
        print(call("follow", rest[0], rest[1]))
    elif cmd == "status":
        print(json.dumps(status(), ensure_ascii=False, indent=1))
    elif cmd == "wait":
        print(json.dumps(wait(rest or None), ensure_ascii=False))
    else:
        sys.exit(__doc__)
