"""The supervisor outside the director: keeps the stream's own processes alive.

  bin/watchdog            run the loop (its own tmux window `watchdog`, started by bin/up)
  bin/watchdog once       one look, print what it sees, restart nothing

Every 20 s:
  - director, narrator, chatter, client: a process that is gone in two looks running is started
    again in its tmux window (at most 3 times in 30 minutes, then the operator is told);
  - the client that sits "disconnected" (runtime/logs/client.log says so, or the server says the
    player Claude is not connected): the client is stopped and started again;
  - a frozen director (runtime/director-heartbeat older than 2 minutes while the server
    answers): restarted;
  - a stalled server (RCON does not answer, or the tick stands still while Claude is connected):
    written to runtime/attention.json. NOTHING is restarted for that.

It never restarts or signals the game server, OBS, or VOICEVOX, and never touches stream
settings: only the four windows above. What it cannot fix goes to runtime/attention.json with the
command to run. Log: runtime/logs/watchdog.log.
"""
import re
import subprocess
import sys
import time

from . import attention
from .paths import ROOT, RUNTIME

SESSION = "factorio"
LOG = RUNTIME / "logs" / "watchdog.log"
HEARTBEAT = RUNTIME / "director-heartbeat"
OWN_BEAT = RUNTIME / "watchdog-heartbeat"
CLIENT_LOG = RUNTIME / "logs" / "client.log"
EVERY = 20
FROZEN = 120          # seconds without a director heartbeat
GRACE = {"director": 120, "narrator": 60, "chatter": 60, "client": 240}  # after a (re)start
LIMIT, WINDOW = 3, 1800   # restarts of one service in this many seconds

# window -> (process pattern for pgrep -f, command run in the window)
SERVICES = {
    "director": (r"bin/director", "bin/director"),
    "narrator": (r"agent\.narrator import main", "bin/narrator 2>&1 | tee runtime/logs/narrator.log"),
    "chatter": (r"agent\.chatter import main", "bin/chatter 2>&1 | tee runtime/logs/chatter.log"),
    "client": (r"x64/factorio --mp-connect", "bin/client 2>&1 | tee runtime/logs/client.log"),
}
# Never matched, never signalled: the server (x64/factorio --start-server), obs, voicevox.
CLIENT_DEAD = re.compile(r"MultiplayerManager failed|to\(Disconnected\)|to\(WaitingForUserToSaveOrQuitAfterServerLeft\)"
                         r"|Couldn't establish network communication")
CLIENT_LIVE = re.compile(r"to\(InGame\)")


def log(text):
    line = f"{time.strftime('%H:%M:%S')} {text}"
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def sh(*args, timeout=15):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout, cwd=ROOT)
    except (OSError, subprocess.SubprocessError):
        return None


def alive(pattern):
    r = sh("pgrep", "-f", pattern)
    return bool(r and r.stdout.strip())


def windows():
    r = sh("tmux", "list-windows", "-t", SESSION, "-F", "#W")
    return r.stdout.split() if r and r.returncode == 0 else None


def client_log_state(text):
    """"dead" when the client's log shows a disconnect after its last join, "live" when it is
    in the game, None when the log says neither."""
    state = None
    for line in text.splitlines():
        if CLIENT_LIVE.search(line):
            state = "live"
        elif CLIENT_DEAD.search(line):
            state = "dead"
    return state


def server():
    """(answers, tick, claude connected) from one tiny RCON call; (False, None, None) on a timeout."""
    from . import rcon
    try:
        out = rcon.lua('local p = game.get_player("Claude") rcon.print(game.tick .. " " .. tostring(p ~= nil and p.connected))',
                       timeout=8).split()
        return True, int(out[0]), out[1] == "true"
    except Exception:
        return False, None, None


def restart(name, state, why, dry=False):
    """Start the service again in its window. Returns True when it was (or would be) done."""
    now = time.time()
    recent = [t for t in state.setdefault("restarts", {}).setdefault(name, []) if now - t < WINDOW]
    state["restarts"][name] = recent
    if len(recent) >= LIMIT:
        attention.note("watchdog", f"restart:{name}", f"{name} was restarted {LIMIT} times in {WINDOW // 60} minutes and is down again ({why})",
                       f"tmux attach -t {SESSION}:{name}   # read the error; then: bin/up")
        return False
    if dry:
        log(f"would restart {name}: {why}")
        return True
    names = windows()
    if names is None:
        attention.note("watchdog", "tmux", f"the tmux session {SESSION} is gone", "bin/up")
        return False
    command = f"cd {ROOT} && {SERVICES[name][1]}"
    if name == "client":
        # The game is a child of bin/client: without this a second client would join as Claude.
        sh("pkill", "-f", SERVICES["client"][0])
        time.sleep(3)
    if name in names:
        r = sh("tmux", "respawn-window", "-k", "-t", f"{SESSION}:{name}", command)
    else:
        r = sh("tmux", "new-window", "-d", "-t", SESSION, "-n", name, command)
    recent.append(now)
    state.setdefault("started", {})[name] = now
    if name == "client":
        # OBS loses the game picture when the client's display restarts (a black stream):
        # re-attach the capture once the new client is up.
        subprocess.Popen("sleep 30; bin/obs refresh", shell=True, cwd=ROOT,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    log(f"restarted {name}: {why}" + ("" if r and r.returncode == 0 else f" (tmux said: {(r.stderr.strip() if r else 'no answer')[:120]})"))
    return True


def look(state, dry=False):
    """One look at everything. Returns the lines of what was seen."""
    now = time.time()
    seen = []
    started = state.setdefault("started", {})
    missing = state.setdefault("missing", {})
    answers, tick, connected = server()

    # 1. the server: reported, never restarted
    if not answers:
        state["silent"] = state.get("silent", 0) + 1
        seen.append(f"server: no RCON answer ({state['silent']} looks)")
        if state["silent"] >= 3:
            attention.note("watchdog", "server", "the game server does not answer RCON (stalled, saving for long, or gone). "
                           "The watchdog never restarts it", "tail -5 runtime/logs/server.log; pgrep -f 'factorio --start-server' "
                           "|| echo 'server process is gone: start it with bin/up'", level="alarm")
    else:
        if state.get("silent", 0) >= 3:
            log("server: answers again")
        state["silent"] = 0
        attention.clear("watchdog", "server")
        last = state.get("tick")
        if last and tick == last[0] and connected:
            if now - last[1] > 120:
                attention.note("watchdog", "tick", f"the game tick stands at {tick} for {int(now - last[1])} s although Claude is connected "
                               "(paused?)", "bin/rcon -l 'rcon.print(tostring(game.tick_paused))'")
        else:
            state["tick"] = (tick, now)
            attention.clear("watchdog", "tick")
        seen.append(f"server: tick {tick}, Claude {'connected' if connected else 'NOT connected'}")

    # 2. processes
    for name, (pattern, _) in SERVICES.items():
        if now - started.get(name, 0) < GRACE[name]:
            seen.append(f"{name}: just started")
            continue
        if alive(pattern):
            missing[name] = 0
            attention.clear("watchdog", f"restart:{name}")
            seen.append(f"{name}: running")
            continue
        missing[name] = missing.get(name, 0) + 1
        seen.append(f"{name}: not running ({missing[name]} looks)")
        if missing[name] >= 2 and restart(name, state, "no process", dry):
            missing[name] = 0

    # 3. the client that runs but is not in the game
    if now - started.get("client", 0) >= GRACE["client"] and alive(SERVICES["client"][0]):
        try:
            said = client_log_state(CLIENT_LOG.read_text(encoding="utf-8", errors="replace")[-200000:])
        except OSError:
            said = None
        out = said == "dead" or (answers and connected is False)
        state["client_out"] = state.get("client_out", 0) + 1 if out else 0
        if out:
            seen.append(f"client: disconnected (log: {said}, server: {'connected' if connected else 'not connected'}; {state['client_out']} looks)")
        if state["client_out"] >= 3 and answers:   # a server that does not answer cannot take it back
            if restart("client", state, f"disconnected (log: {said})", dry):
                state["client_out"] = 0

    # 4. the director that runs but does not move
    if now - started.get("director", 0) >= GRACE["director"] and alive(SERVICES["director"][0]):
        try:
            age = now - HEARTBEAT.stat().st_mtime
        except OSError:
            age = None   # a director from before the heartbeat: leave it
        if age is not None:
            seen.append(f"director: heartbeat {int(age)} s ago")
            if age > FROZEN and answers:
                restart("director", state, f"no heartbeat for {int(age)} s", dry)
    try:
        OWN_BEAT.write_text(str(int(now)))
    except OSError:
        pass
    return seen


def main():
    args = sys.argv[1:]
    if args and args[0] in ("-h", "--help"):
        sys.exit(__doc__)
    state = {}
    if args[:1] == ["once"]:
        print("\n".join(look(state, dry=True)))
        return
    # Everything that runs now counts as just seen; nothing is restarted in the first minute.
    log("watchdog started: " + ", ".join(SERVICES) + "; the server and OBS are never touched")
    while True:
        try:
            look(state)
        except Exception as error:   # the watchdog itself must not die
            log(f"error: {error!r}"[:300])
        time.sleep(EVERY)
